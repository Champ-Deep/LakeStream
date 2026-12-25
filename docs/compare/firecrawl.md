# LakeStream and self-hosted Firecrawl

Both read web pages on your own server. They answer different questions:

- **Firecrawl** gives you a page: clean Markdown for a program or a language model.
- **LakeStream** gives you a table: rows from many pages, with the words each value was read from.

Choose Firecrawl when you want Markdown soon, a large community, or a hosted service you do not have
to run. Choose LakeStream when the result is a list that somebody has to trust and keep up to date.

This page was written by the people who make LakeStream. Firecrawl's side is from its own
[README](https://github.com/firecrawl/firecrawl), its
[self-hosting guide](https://docs.firecrawl.dev/contributing/self-host) (reviewed 16 December 2026,
release v2.11.162), its page
[Open source or Cloud](https://docs.firecrawl.dev/contributing/open-source-or-cloud) and its Compose
file, read on 24 December 2026. We have not run it side by side
with LakeStream.

| | LakeStream | Firecrawl on your own server |
| --- | --- | --- |
| You ask with | A sentence, or columns and addresses | An address, and the format you want |
| You get | A table with rows from all pages, and on request also from [the page behind each row](../DATA_LAYER.md#datasets) | One result for each page: Markdown, HTML, or JSON with a model connected |
| Source of a value | The words around it and the page, for every value | The page's address and its Markdown |
| The same pages again on a schedule | Yes, with new, changed and gone rows | Not named in its self-hosting pages |
| Screens | A web app to ask, check and download | An API. The dashboard is part of Firecrawl Cloud |
| Pages that refuse a normal browser | Two stronger browsers are included | Its stronger engine, Fire-engine, is not included |
| Keys for the API | On from the start, one for each product | Off in the default setup; it needs a database design of its own |
| A language model | Required for most tables | Only for extraction |
| What runs | One service and Postgres, plus the model. The web app adds itself, a worker and Redis | API, browser service, Redis, RabbitMQ and Postgres |
| Easiest start | The three steps in the [README](../../README.md#start-it), with a model file to download | [Firecrawl Local](https://docs.firecrawl.dev/quickstarts/firecrawl-local), one program for your own machine that is built with Rust. Searches, and pages it cannot load, go to Firecrawl Cloud unless you set `FIRECRAWL_CLOUD=off` |
| Libraries | None. A REST API and MCP | Python, Node and others, and MCP |
| Hosted version | No | Yes, Firecrawl Cloud |
| Licence | MIT | AGPL-3.0, with MIT libraries |

## What the licence means

AGPL-3.0 asks you to offer the source of your changed version to the people who use it over a
network. MIT does not. Ask a lawyer if this decides your choice.

## Moving a job over

If your program asks Firecrawl for a page and then has a model fill in fields, that second step is
what LakeStream does for you:

```bash
curl -s localhost:8090/api/v1/datasets -H "Authorization: Bearer $KEY" \
  -H "content-type: application/json" -H "Idempotency-Key: books-1" -d '{
  "task": "Every book with its price", "urls": ["https://books.toscrape.com/"],
  "columns": [{"name": "Title"}, {"name": "Price"}]}'
```

If you only need the text of a page, `POST /api/v1/pages/fetch` with `{"url": "..."}` gives that too.

More: [how many protected sites open](../benchmark.md), and
[a website as an Excel table](../guides/website-to-excel.md).
