# Shared data layer

One service that reads web pages and searches the web for our products, with one
key for each product and one cache for all of them. Code: `src/datalayer/`. API:
[`openapi.yaml`](../openapi.yaml), shown at `/docs`. It runs inside the adapter
service, so `/fetch` and `/rows` ([CHAMPSET_ADAPTER.md](CHAMPSET_ADAPTER.md))
stay on the same address.

## Run it

1. Put these in `.env.datalayer` (never commit it):

   | Name | Value |
   | --- | --- |
   | `DATA_LAYER_DB_PASSWORD` | Letters and digits only, for example from `openssl rand -hex 24` |
   | `JWT_SECRET` | `openssl rand -hex 32` |
   | `DATA_LAYER_SEARCH_URL` | The address of a LakeCurrent or SearXNG server. SearXNG needs its `json` format switched on. |
   | `ADAPTER_API_TOKEN` | Only for the older `/fetch` and `/rows` |

2. Start it. The tables are created on the first start.

   ```bash
   docker compose --env-file .env.datalayer -f docker-compose.datalayer.yml up -d --build
   ```

3. Make a key for each product. It is shown once.

   ```bash
   docker compose --env-file .env.datalayer -f docker-compose.datalayer.yml exec api \
     python -m src.datalayer.keys create champsets --scopes pages:read search:read
   ```

   `keys list` shows them and `keys revoke <id>` stops one from the next request on.

## Call it

```bash
curl -s localhost:8090/api/v1/pages/fetch -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"url":"https://example.com/"}'
```

A page that cannot be read is a normal answer: `text` is null and `problem` says
why. Use your own fetcher then, and also when the service gives an error.

## Rules it keeps

- An address outside the public web is refused (`src/utils/egress.py`).
- The paid proxy tier is never used here, so a page costs nothing.
- A page with text and a search with results are kept for 24 hours. Failures are
  never kept. `"fresh": true` reads again.
- 120 requests a minute for each key (`DATA_LAYER_RATE_LIMIT`), and 5 pages read
  at the same time (`DATA_LAYER_MAX_FETCHES`). The count is kept in memory, so run
  one API container.
- Every key made or revoked, and every request a rule refused, adds a row to
  `audit`. A row never holds a key or the address that was asked for.
