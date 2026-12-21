---
name: scrape-lab
description: Scrape web pages reliably and cheaply with the team's engine router (Scrapling, LakeStream, Firecrawl), and compare engines on a site.
version: 0.1.0
author: LakeB2B data team
license: internal
platforms: [linux, macos]
metadata:
  hermes:
    tags: [Web Scraping, Crawling, Firecrawl, Scrapling, LakeStream, Benchmark]
    related_skills: [scrapling]
prerequisites:
  commands: [python]
---

# scrape-lab

Use the `scrape_lab` MCP tools for any page fetch that matters. They pick the cheapest engine that works
and escalate only when a page is blocked, so routine pages cost nothing and hard pages still come back.

## Which tool

| Need | Tool |
|------|------|
| Read one page as Markdown | `smart_scrape(url)` |
| Content that loads late (JS) | `smart_scrape(url, wait_selector=".css-of-the-content")` |
| 2-25 pages at once | `batch_scrape(urls)` |
| "Which engine is best for this site?" | `compare_engines(url)` |
| Spend, success rates, what's configured | `scraper_status()` |
| Force one engine (testing) | `smart_scrape(url, engine="firecrawl")` |

Engines, in escalation order:
1. `scrapling_http`: plain HTTP with Chrome TLS fingerprint. ~0.5 s, free. Most company sites.
2. `lakestream`: our in-house scraper.
3. `scrapling_stealth`: stealth Chromium, renders JS, solves Cloudflare Turnstile. 5-20 s, free.
4. `firecrawl`: managed API. Paid per page. PDFs, heavy SPAs, the hardest anti-bot.

## Rules

- Read `tried` in the result. If a domain always escalates to firecrawl, tell the user; they may want a
  `domain_overrides` entry so the cheap attempts are skipped.
- `ok: false` with `blocked_reason: robots` means the site disallows it. Do not retry with another engine.
- `blocked_reason: thin` on a JS site: retry once with a `wait_selector` before escalating by hand.
- Use `web_search` (built-in) to find URLs, then `smart_scrape` to read them.
- Never scrape behind logins, and never collect personal data beyond what the task needs.
- When asked to compare engines, use `compare_engines` and present a small table: engine, ok, seconds, chars, cost.
