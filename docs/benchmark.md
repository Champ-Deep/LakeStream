# How many protected sites open

Fifteen public pages that turn many programs away, read by three open source tools from the same
machine on 24 December 2026. No tool had a paid proxy or a service that solves puzzles.

| | Opened, no screen | Opened, virtual screen |
| --- | --- | --- |
| LakeStream | 8 of 15 | 9 of 15 |
| Scrapling 0.5.4 | 8 of 15 | 9 of 15 |
| Crawl4AI 0.9.7 | 8 of 15 | 8 of 15 |

**The three are level.** On this list, the tool decides less than the address you read from: six
sites stayed shut for all three, with a screen and without. If they matter to you, test from your own office
or server first.

## Every result

Yes means opened. The seconds are for the run without a screen.

| Site | LakeStream | Crawl4AI | Scrapling |
| --- | --- | --- | --- |
| Salesforce, leadership | Yes, 42 s | Yes, 46 s | Yes, 101 s |
| Capterra, a product | Yes, 6 s | Yes, 12 s | Yes, 16 s |
| Oracle, executives | Yes, 3 s | Yes, 10 s | Yes, 15 s |
| IBM, about | Yes, 6 s | Yes, 12 s | Yes, 15 s |
| Adobe, leadership (a "404" page) | Yes, 11 s | Yes, 10 s | Yes, 14 s |
| Walmart, home | Yes, 8 s | Yes, 16 s | Yes, 20 s |
| Nike, home (with an error on it) | Yes, 7 s | Yes, 11 s | Yes, 16 s |
| Home Depot, home | Yes, 3 s | Yes, 10 s | Yes, 16 s |
| Glassdoor, a company | With a screen, 128 s | No | With a screen, 92 s |
| Zillow, home | No, 47 s | No, 36 s | No, 14 s |
| G2, reviews | No, 49 s | No, 37 s | No, 15 s |
| Crunchbase, a company | No, 47 s | No, 36 s | No, 14 s |
| Indeed, a company | No, over 150 s | No, 36 s | No, over 150 s |
| Similarweb, a site | No, 9 s | No, 19 s | No, 15 s |
| Trustpilot, reviews | No, 45 s | No, 37 s | No, 14 s |

LakeStream is quicker on pages that open because it tries a normal browser first. We told the other
two to wait 8 seconds on each page, so that a bot check has time to clear. Do not read the seconds
as a race. It is slower to give up, because it tries three browsers.

## What to know before you use these numbers

- **One day, one run of each kind.** Sites change their minds: in earlier runs that day LakeStream opened Zillow through
  another connection of the same machine.
- **A data centre address**, behind a gateway that opens the encrypted connection itself. Sites
  trust both less than an office line. All three tools had the same way out.
- **Adobe and Nike count as opened**, since the site answered the browser. Adobe's address no longer
  exists, and part of Nike's page came from hosts that this network does not allow.
- **What counts as opened:** at least 600 characters that a person can read, and no refusal or bot check. The script
  applies the same rule to every tool, and it can keep the pages so that you can look at them.
- **It is our own test.** We make LakeStream, and we chose the sites for it in October 2026. One of its
  three browsers is started through Scrapling, so those two are no independent rivals. If a tool should be set up better, please open an issue.
- Firecrawl on your own server is not in the table, because we have not run it here.

A larger test by somebody else is at
[proxier.com/benchmarks/open-scraping](https://proxier.com/benchmarks/open-scraping). It uses home
connections, and there the open browsers open far more. For its best eight tools, that is between
43% and 100% of the sites behind a known kind of protection, and 20% to 40% of the sites that built
their own.

## Run it yourself

Each tool needs its own Python environment. The sites are in
[refusal_urls.txt](../benchmarks/refusal_urls.txt), the script is
[compare_bench.py](../benchmarks/compare_bench.py).

```bash
python benchmarks/compare_bench.py lakestream --keep pages
pip install crawl4ai==0.9.7 && python benchmarks/compare_bench.py crawl4ai --keep pages
pip install "scrapling[fetchers]==0.5.4" && python benchmarks/compare_bench.py scrapling --keep pages
```

For the run with a virtual screen, put `xvfb-run -a` in front, and for LakeStream also
`PLAYWRIGHT_HEADLESS=false`.

The addresses are read once each, at walking pace. Please keep it that way.
