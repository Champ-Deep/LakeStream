# Shared data layer

One service that reads web pages, searches the web and buys contact data for our
products, with one key and one spend cap for each product and one cache for all. Code: `src/datalayer/`. API:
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
   | `DATA_LAYER_TREG_KEY` | A Treg token. Leave it empty and paid lookups answer 503. |
   | `DATA_LAYER_HARBINGER_WEBHOOK_SECRETS` | Only for events from Harbinger, see [Bounces from Harbinger](#bounces-from-harbinger) |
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

## Paid lookups

`POST /api/v1/lookups` buys one answer through [Treg](https://treg.to): a person, a
company, a work email, an email check or a phone number. It can spend money only
when a person has done both of these on the server:

1. Set `DATA_LAYER_TREG_KEY`.
2. Raised the product's cap, which starts at $0:

   ```bash
   docker compose --env-file .env.datalayer -f docker-compose.datalayer.yml exec api \
     python -m src.datalayer.spend cap harbinger --daily 5 --monthly 50
   ```

How the money is counted:

- Each request names the most it may cost (`max_cost_usd`, at most $5). That amount
  is held against the daily and the monthly cap before the call, one request at a
  time, and settled to the real charge after it. Over a cap the answer is 402 and
  nothing is called.
- `max_cost_usd` is passed to Treg. Where a provider takes a limit it cannot be passed.
  For other providers Treg only compares it with its estimate before the call, so a real
  charge can be higher. The ledger counts the real charge, so one such call can go over
  the cap and the next one is refused.
- When the charge is not known (a timeout, a slow provider), the whole amount stays
  held, over midnight and month end too, and the lookup is `pending`.
  - Treg named the call: reading the lookup again, or asking the same question again,
    checks with Treg and is free. The service also checks every hour. After an hour with
    no result and a charge of $0 it is settled as failed.
  - Treg never answered (a timeout): asking the same question again within 24 hours sends
    the same request with the same reference and uses the money already held. Reading it
    or the hourly check cannot help, because the question itself is not stored. The 24
    hours are our assumption: Treg does not say how long it knows a reference. If it
    forgets one sooner, that lookup is paid twice and only the second charge is counted.
  - If it never settles, `spend show` lists it, and a person looks it up at Treg and runs
    `spend settle <id> <usd>`.
- The same `Idempotency-Key` never pays twice. An answer bought in the last 30 days
  is given to every product for free. `from_cache` and the $0 cost show that it was
  bought before, never by whom. After that the answer and the hashes of the question
  are erased, and the spend row stays.
- Two products that ask the same new question at the same moment both pay. Inside one
  product the second request gets a 409 until the first is stored.
- An error here is never a reason to call Treg directly, or the cap means nothing.

## Wrong records and health scores

`POST /api/v1/record-reports` takes a hard bounce or a wrong person, by `lookup_id` or
by `address_uid` (a hash, so the address is not sent again). Every stored answer with
that address is flagged for all products and never given as good again. If a provider
sells the same wrong answer later, it arrives flagged, and repeats of that question get
it back flagged and free. Two hashes stay for that, of the address and of the answer.

`GET /api/v1/sources` gives each source a score from 0 to 100 over 7 days: the share of
usable answers times the share not reported wrong. Under 20 calls there is no score.
Dead links and missing pages do not count against a source.

## Bounces from Harbinger

Harbinger can report bounces by itself, with a signed `contact.bounced` event to
`POST /api/v1/webhooks/harbinger`. It does the same as a `hard_bounce` report by
`address_uid`. A person switches it on:

1. In Harbinger, Settings, Connected apps: add `https://<this server>/api/v1/webhooks/harbinger`
   with the event `contact.bounced`. Harbinger shows a secret once.
2. Put the secret in `DATA_LAYER_HARBINGER_WEBHOOK_SECRETS` here and restart. Harbinger
   sends one person's bounces for each app added, so several people need several secrets,
   separated by spaces. A changed secret can stand next to the old one the same way.
3. Switch the app on in Harbinger. Its server also needs `OUTBOUND_WEBHOOKS=on`.

A wrong signature, or one older than 5 minutes, gets a 401. The same event again
changes nothing. Other events get a 204 and are not stored. All events together share one
limit of 120 a minute. Over it Harbinger is told when to try again, and does.

## Rules it keeps

- An address outside the public web is refused (`src/utils/egress.py`).
- The paid proxy tier is never used here, so a page costs nothing. Only lookups cost money.
- A page is read the cheapest way that works: `direct`, then `browser`, then `hard`. After two
  pages in a row of a site needed a browser or a stealth engine, the next one starts there.
  After a week the cheap ways are tried again. A site that refused every way twice in a row is
  spared the stealth engines for 6 hours.
- A page with text and a search with results are kept for 24 hours. Failures are
  never kept. `"fresh": true` reads again.
- 120 requests a minute for each key (`DATA_LAYER_RATE_LIMIT`), and 5 pages read
  at the same time (`DATA_LAYER_MAX_FETCHES`). The count is kept in memory, so run
  one API container.
- Every key made or revoked, and every request a rule refused, adds a row to
  `audit`. A row never holds a key or the address that was asked for.

## MCP

`/mcp` offers the same seven actions as tools, over streamable HTTP, with the same key,
scopes, cap and audit. It speaks MCP 2026-07-28 and 2025-11-25.

```json
{ "mcpServers": { "data-layer": { "type": "http", "url": "http://localhost:8090/mcp",
  "headers": { "Authorization": "Bearer <key>" } } } }
```

`start_lookup` and `create_record_report` first answer with a preview. They run only when
called again with `confirm: true` and the preview's `idempotency_key`, after the person
agreed. Give an agent a key without `lookups:write` when it should never spend.
