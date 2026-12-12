# -*- coding: utf-8 -*-
"""
steam_item_grant — серверная выдача предметов через официальный Steam Inventory Service.

ГРАНИЦЫ ПРИМЕНИМОСТИ (прочитай перед использованием):
  * Работает ТОЛЬКО для твоего собственного AppID, по которому ты зарегистрирован
    партнёром Steamworks и сам описал item definitions.
  * publisher Web API key — это СЕРВЕРНЫЙ СЕКРЕТ. Он не кладётся в клиент игры,
    не коммитится в git и живёт только в config.json на бэкенде.
  * Это НЕ инструмент для CS2 (AppID 730) и не для чужих игр. AddItem по чужому
    appid Valve отклонит: ключ привязан к твоему приложению, выдавать можно только
    в свою экономику.

Поток (ровно та схема, что на диаграмме):
  1) Игровой клиент получает auth ticket (SDK: GetAuthTicketForWebApi) и шлёт его сюда.
  2) authenticate_user_ticket() проверяет тикет у Valve -> подтверждённый SteamID.
  3) add_item() выдаёт предмет(ы) по itemdefid в инвентарь этого SteamID.
"""

import argparse
import json
import logging
import os
import time
import uuid
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except Exception:  # на случай старого urllib3
    from requests.packages.urllib3.util.retry import Retry  # type: ignore


HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"

# Публичные host'ы Steam Web API. Для вызовов с publisher key правильный —
# партнёрский (partner.steam-api.com). api.steampowered.com оставлен как запасной.
PARTNER_HOST = "https://partner.steam-api.com"


class SteamApiError(Exception):
    """Любая ошибка со стороны Steam Web API или сети при обращении к нему."""


# --------------------------------------------------------------------------- #
# Логирование                                                                 #
# --------------------------------------------------------------------------- #
def _build_logger():
    log = logging.getLogger("steam_item_grant")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    log.addHandler(stream)

    # Пишем в общий ../logs, если он есть (как у остальных скриптов); иначе — локально.
    for candidate in (HERE.parent / "logs", HERE):
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(candidate / "steam_item_grant.log", encoding="utf-8")
            fh.setFormatter(fmt)
            log.addHandler(fh)
            break
        except Exception:
            continue
    return log


LOG = _build_logger()


# --------------------------------------------------------------------------- #
# Конфиг                                                                       #
# --------------------------------------------------------------------------- #
def load_config(path=DEFAULT_CONFIG):
    path = Path(path)
    if not path.exists():
        raise SteamApiError(
            f"Нет файла конфигурации: {path}. Скопируй config.example.json в config.json "
            f"и впиши свой app_id и publisher_key."
        )
    with path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    cfg.setdefault("api_base", PARTNER_HOST)
    for key in ("app_id", "publisher_key"):
        if not cfg.get(key) or str(cfg[key]).startswith(("YOUR_", "PASTE_")):
            raise SteamApiError(f"В config.json не заполнено поле '{key}'.")
    # app_id всегда строкой в query — так Steam её и ждёт.
    cfg["app_id"] = str(cfg["app_id"])
    return cfg


# --------------------------------------------------------------------------- #
# HTTP-сессия, устойчивая к сетевым сбоям                                      #
# --------------------------------------------------------------------------- #
def build_session(total_retries=4, backoff=0.6):
    """Сессия с автоповтором на 429/5xx и на обрывах соединения."""
    session = requests.Session()
    retry = Retry(
        total=total_retries,
        connect=total_retries,
        read=total_retries,
        backoff_factor=backoff,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _request(method, url, *, params=None, data=None, timeout=15, session=None):
    """
    Один вызов с устойчивостью к смене сетевого адаптера: при ConnectionError
    пересоздаём сессию (старые сокеты после переключения адаптера мертвы) и
    пробуем ещё раз.
    """
    own = session is None
    if own:
        session = build_session()
    try:
        for attempt in (1, 2):
            try:
                resp = session.request(method, url, params=params, data=data, timeout=timeout)
                break
            except requests.exceptions.ConnectionError as exc:
                if attempt == 2:
                    raise SteamApiError(f"Сеть недоступна при вызове {url}: {exc}") from exc
                LOG.warning("Обрыв соединения, пересоздаю сессию и повторяю: %s", exc)
                session.close()
                session = build_session()
                time.sleep(1.0)
        if resp.status_code != 200:
            raise SteamApiError(f"{url} вернул HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SteamApiError(f"{url} вернул не JSON: {resp.text[:300]}") from exc
    finally:
        if own:
            session.close()


def _make_request_id():
    """uint64 для идемпотентности AddItem (повтор с тем же id не дублирует выдачу)."""
    return uuid.uuid4().int & ((1 << 63) - 1)


# --------------------------------------------------------------------------- #
# Фаза 1 — проверка игрока                                                     #
# --------------------------------------------------------------------------- #
def authenticate_user_ticket(cfg, ticket_hex, session=None):
    """
    Проверяет auth ticket у Valve и возвращает подтверждённый SteamID.
    Личность игрока устанавливает сервер Steam, а не клиент.
    """
    url = f"{cfg['api_base']}/ISteamUserAuth/AuthenticateUserTicket/v1/"
    params = {"key": cfg["publisher_key"], "appid": cfg["app_id"], "ticket": ticket_hex}
    data = _request("GET", url, params=params, session=session)

    params_out = (data.get("response") or {}).get("params") or {}
    result = params_out.get("result")
    if result != "OK":
        raise SteamApiError(f"Тикет не прошёл проверку: {data.get('response')}")
    if params_out.get("vacbanned") or params_out.get("publisherbanned"):
        LOG.warning("Игрок %s помечен как banned — решай по своей политике.",
                    params_out.get("steamid"))
    steamid = params_out["steamid"]
    LOG.info("Тикет подтверждён, SteamID=%s", steamid)
    return steamid


# --------------------------------------------------------------------------- #
# Фаза 2 — выдача предмета                                                     #
# --------------------------------------------------------------------------- #
def add_item(cfg, steamid, itemdefids, *, request_id=None, item_props=None,
             notify=True, session=None):
    """
    Выдаёт предмет(ы) в инвентарь игрока. itemdefids — список id из твоей
    опубликованной схемы item definitions.

    request_id: для идемпотентности. Сохрани его на своей стороне на одно
    «намерение выдать» — повтор с тем же request_id не создаст дубль.
    """
    if not itemdefids:
        raise SteamApiError("Пустой список itemdefids.")
    if request_id is None:
        request_id = _make_request_id()

    url = f"{cfg['api_base']}/IInventoryService/AddItem/v1/"
    form = {
        "key": cfg["publisher_key"],
        "appid": cfg["app_id"],
        "steamid": str(steamid),
        "requestid": str(request_id),
        "notify": "true" if notify else "false",
    }
    for i, defid in enumerate(itemdefids):
        form[f"itemdefid[{i}]"] = str(defid)
    if item_props:
        for i, props in enumerate(item_props):
            form[f"itempropsjson[{i}]"] = json.dumps(props, ensure_ascii=False)

    data = _request("POST", url, data=form, session=session)
    response = data.get("response") or {}
    # Steam возвращает выданные предметы строкой JSON в item_json.
    item_json = response.get("item_json")
    items = json.loads(item_json) if item_json else response
    LOG.info("Выдано игроку %s: itemdefids=%s (request_id=%s)", steamid, itemdefids, request_id)
    return items


# --------------------------------------------------------------------------- #
# Удобный сквозной сценарий: тикет -> выдача                                   #
# --------------------------------------------------------------------------- #
def grant_by_ticket(cfg, ticket_hex, itemdefids, *, request_id=None):
    """Полный поток одним вызовом: проверить тикет и выдать предметы."""
    with build_session() as session:
        steamid = authenticate_user_ticket(cfg, ticket_hex, session=session)
        return add_item(cfg, steamid, itemdefids, request_id=request_id, session=session)


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #
def _parse_ids(raw):
    return [int(x) for x in str(raw).replace(",", " ").split()]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Серверная выдача предметов Steam Inventory Service")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Путь к config.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("auth", help="Проверить auth ticket -> SteamID")
    p_auth.add_argument("ticket", help="Hex-строка auth ticket от клиента")

    p_grant = sub.add_parser("grant", help="Выдать предмет(ы) на известный SteamID")
    p_grant.add_argument("steamid", help="SteamID64 игрока")
    p_grant.add_argument("itemdefids", help="id предметов, через запятую или пробел")

    p_flow = sub.add_parser("grant-by-ticket", help="Проверить тикет и сразу выдать")
    p_flow.add_argument("ticket", help="Hex-строка auth ticket")
    p_flow.add_argument("itemdefids", help="id предметов, через запятую или пробел")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    try:
        if args.cmd == "auth":
            print(authenticate_user_ticket(cfg, args.ticket))
        elif args.cmd == "grant":
            result = add_item(cfg, args.steamid, _parse_ids(args.itemdefids))
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.cmd == "grant-by-ticket":
            result = grant_by_ticket(cfg, args.ticket, _parse_ids(args.itemdefids))
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except SteamApiError as exc:
        LOG.error("%s", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
