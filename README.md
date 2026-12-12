# Steam item grant (server side)

A small backend module for granting in-game items through the official
[Steam Inventory Service](https://partner.steamgames.com/doc/features/inventory).

Flow:

1. The game client gets an auth ticket (`GetAuthTicketForWebApi`) and sends it to your backend.
2. `authenticate_user_ticket()` verifies the ticket with Valve and returns a confirmed SteamID.
3. `add_item()` grants items by `itemdefid` to that SteamID.

## Important limits

- Works **only for your own AppID**, registered in Steamworks, with item definitions you published.
- The publisher Web API key is a **server secret**. It never goes into the game client or into git;
  it lives only in `config.json` on the server.
- Granting items in someone else's game is not possible: Valve rejects calls for an AppID your key does not own.

## Setup

```bash
pip install -r requirements.txt
cp config.example.json config.json   # put your app_id and publisher_key here
```

## Usage

```bash
# verify a player's auth ticket -> SteamID
python steam_item_grant.py auth <ticket_hex>

# grant items to a known SteamID
python steam_item_grant.py grant <steamid64> "100,101"

# verify the ticket and grant in one step
python steam_item_grant.py grant-by-ticket <ticket_hex> "100,101"
```

Or import it from your own web handler (Flask, FastAPI, a bot):

```python
from steam_item_grant import load_config, authenticate_user_ticket, add_item

cfg = load_config()
steam_id = authenticate_user_ticket(cfg, ticket_hex)
add_item(cfg, steam_id, [100, 101])
```

## Reliability

- HTTP session with automatic retries on 429 / 5xx and dropped connections.
- Every grant carries a unique request id, so a retried request does not grant twice.
- Clear errors for a missing or unfilled config.

## License

MIT
