# LakeStream

**Ask for data. Get a table.** LakeStream turns a question into a table, with the source beside
every value. It runs on your own server, and its code is open under the MIT licence.

![A person asks for every book on a site and gets a table with titles and prices](docs/images/collect.gif)

The site in the recording is a practice shop whose prices never change. We altered three stored rows
before the last step, so that there was something to find.

You write what you want to know. LakeStream proposes the columns, reads the pages, and fills one
row for each thing it finds. Select a value to see the words it was read from and the page they
stand on:

![A price in the table, opened, with the sentence on the page and the address of the page](docs/images/source.jpg)

## Start it

You need Docker, two passwords that you make up, and a language model. For questions without an
address you also need a [SearXNG](https://github.com/searxng/searxng) search server. The model can be a small one on
the same machine: LakeStream is tested with Qwen 3.5 4B on four processor cores.

```bash
git clone https://github.com/Champ-Deep/LakeStream.git && cd LakeStream
# 1. Write .env.datalayer (docs/DATA_LAYER.md, "Run it", lists the values) and put a model at ./models/model.gguf
# 2. Start the service, its database and the model
docker compose --env-file .env.datalayer -f docker-compose.datalayer.yml --profile model up -d --build
# 3. Make a key
docker compose --env-file .env.datalayer -f docker-compose.datalayer.yml exec api \
  python -m src.datalayer.keys create lakestream --scopes datasets:read datasets:write
```

Then ask for a table:

```bash
curl -s localhost:8090/api/v1/datasets -H "Authorization: Bearer $KEY" \
  -H "content-type: application/json" -H "Idempotency-Key: first-try" -d '{
  "task": "Every book with its price", "urls": ["https://books.toscrape.com/"],
  "columns": [{"name": "Title"}, {"name": "Price"}], "max_pages": 4}'
```

The answer has an `id`. `GET /api/v1/datasets/{id}/rows` gives the rows, each with its quotes and
its page, and `/pages` says what happened on every page. To do the same in a browser, connect the web app:
[The Collect screen](docs/DATA_LAYER.md#the-collect-screen).

## What it does

- **Plans before it collects.** One sentence becomes columns and web searches that you can change.
  Or paste only the address of a page: LakeStream looks at it and suggests its columns, each with a
  value from the page.
- **Shows its source.** A value whose words are not on the page is dropped, so a model cannot make
  one up. It can still pick the wrong column, which is why the words are there to check.
- **Follows lists** to page 2, 3 and so on, up to the limits you set.
- **Opens the page behind each row**, when you ask for it, and fills the columns that the list leaves out.
- **Watches.** The same pages again every day, week or month, with a list of new, changed and gone rows.
- **Says why a page is missing**, for example that the site refused, instead of leaving a gap.
- **Works with your tools.** Excel and CSV with the source of each value, a [REST API](openapi.yaml), and an
  MCP server so that Claude and other agents can ask for a table. A step that changes something
  is previewed first.

## How it reads a page

It tries the cheapest way first and goes on only when a site refuses:

1. A plain request, which takes a fraction of a second.
2. A normal browser, for pages that are built by scripts.
3. Two browsers made for sites that turn automation away. They are slow and need about 1 GB of memory each.
4. Your own proxy, only if you set one. Nothing here buys access or logs in for you.

What works for a site is remembered, so the next page starts there.

### What it opens, and what it does not

On 24 December 2026 it opened 8 of 15 well-known sites that turn programs away, from a data centre and
without a paid proxy. Crawl4AI and Scrapling opened the same 8. G2, Crunchbase, Indeed, Similarweb,
Trustpilot and Zillow stayed shut for all three. [Every result, with its limits](docs/benchmark.md).

It reads public pages. Pages behind a login stay closed. One of its browsers can pass a check that only
looks at the browser; a puzzle with pictures ends the attempt. Tables, lists and product pages work best. A picture of a table does not work, and values
inside long paragraphs depend on how good your model is.

## Compare

- [LakeStream and self-hosted Firecrawl](docs/compare/firecrawl.md): which one fits what
- [How many protected sites open](docs/benchmark.md), with the script to run it yourself
- [What comes back when you ask for a table](docs/tables.md): 770 rows from 18 public pages
- [Turn a website into an Excel table](docs/guides/website-to-excel.md), step by step

## More in this repository

| You want to | Read |
| --- | --- |
| Run datasets, watches, page reading and search as one service | [docs/DATA_LAYER.md](docs/DATA_LAYER.md) |
| Run the web app with its crawler, and deploy it | [docs/DEPLOYMENT_GUIDE.md](docs/DEPLOYMENT_GUIDE.md) |
| Crawl a whole domain for articles, contacts and prices | [docs/API.md](docs/API.md) |
| See what technology a site uses | [docs/TECH_CATALOG.md](docs/TECH_CATALOG.md) |
| Open a table in ChampSets | [docs/CHAMPSET_ADAPTER.md](docs/CHAMPSET_ADAPTER.md) |
| Know how refused pages are handled | [docs/stealth-fallback.md](docs/stealth-fallback.md) |

## Work on it

Python 3.12 or newer.

```bash
make install-dev
make test
make lint
```

Open a pull request with what you changed and how you tried it. Site owners' terms and the privacy
law where you are apply to what you collect.

[MIT](LICENSE). Copyright 2026 Lake B2B.
