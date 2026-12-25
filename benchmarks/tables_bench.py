"""Ask a running data layer for tables from public pages, and count what came back.

    DATA_LAYER=http://127.0.0.1:8090 DATA_LAYER_KEY=... python benchmarks/tables_bench.py [name ...]

The key needs ``datasets:read`` and ``datasets:write``. Results: docs/tables.md.
"""

from __future__ import annotations

import os
import sys
import time
from uuid import uuid4

import httpx

ROWS = 200  # the most that are asked for and counted
PAGES = {
    "node": ("Node.js releases with their codename, status and first release date",
             "https://nodejs.org/en/about/previous-releases",
             ["Version", "Codename", "First released", "Status"]),
    "oracle-prices": ("Oracle cloud services with unit price",
                      "https://www.oracle.com/cloud/price-list/",
                      ["Service", "Unit price", "Metric"]),
    "oracle-leaders": ("Every executive with their job title",
                       "https://www.oracle.com/corporate/executives/", ["Name", "Job title"]),
    "salesforce-leaders": ("Every leader with their role",
                           "https://www.salesforce.com/company/leadership/", ["Name", "Role"]),
    "salesforce-prices": ("Every plan with its price",
                          "https://www.salesforce.com/sales/pricing/",
                          ["Plan", "Price", "Description"]),
    "nike": ("Every shoe with its category and price",
             "https://www.nike.com/w/mens-shoes-nik1zy7ok", ["Shoe", "Category", "Price"]),
    "books": ("Books with price and link", "https://books.toscrape.com/",
              ["Title", "Price", "Link"]),
    "one-book": ("UPC, price, tax and stock of this book",
                 "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
                 ["Title", "UPC", "Price without tax", "Tax", "Number of reviews"]),
    "pypi": ("Facts about the package httpx: version, licence, author, Python version needed",
             "https://pypi.org/project/httpx/",
             ["Package", "Version", "Licence", "Author", "Python version"]),
    "pub.dev": ("Packages with description, likes and version", "https://pub.dev/packages",
                ["Package", "Description", "Likes", "Version"]),
    "hex.pm": ("Popular packages with version and downloads", "https://hex.pm/packages",
               ["Package", "Version", "Downloads"]),
    "packagist": ("Popular PHP packages with description and installs",
                  "https://packagist.org/explore/popular",
                  ["Package", "Description", "Installs"]),
    "rubygems": ("The most downloaded gems with their downloads", "https://rubygems.org/stats",
                 ["Gem", "Downloads"]),
    "github": ("Trending repositories with description, language and stars",
               "https://github.com/trending",
               ["Repository", "Description", "Language", "Stars"]),
    "hacker-news": ("The stories on the front page with points and author",
                    "https://news.ycombinator.com/", ["Title", "Points", "Author"]),
    "jobs": ("Companies that are hiring, with the job", "https://news.ycombinator.com/jobs",
             ["Company", "Job", "Link"]),
    "terraform": ("Every released version with its link",
                  "https://releases.hashicorp.com/terraform/", ["Version", "Link"]),
    "kafka": ("Every Kafka release folder with its date",
              "https://archive.apache.org/dist/kafka/", ["Release", "Date"]),
}


def collect(name: str) -> str:
    task, url, columns = PAGES[name]
    started = time.monotonic()
    with httpx.Client(
            base_url=os.environ.get("DATA_LAYER", "http://127.0.0.1:8090") + "/api/v1",
            headers={"Authorization": f"Bearer {os.environ['DATA_LAYER_KEY']}"},
            timeout=60) as api:
        given = api.post("/datasets", headers={"Idempotency-Key": uuid4().hex}, json={
            "task": task, "urls": [url], "columns": [{"name": c} for c in columns],
            "max_pages": 1, "max_rows": ROWS})
        given.raise_for_status()
        at = f"/datasets/{given.json()['id']}"
        while api.get(at).json()["status"] in ("queued", "running"):
            time.sleep(1)
        seconds = time.monotonic() - started
        rows = api.get(f"{at}/rows", params={"limit": ROWS}).json()["data"]
        page = api.get(f"{at}/pages").json()["data"][0]
    filled = ", ".join(f"{c} {sum(bool(r['cells'].get(c)) for r in rows)}" for c in columns)
    how = page["problem"] or page["source"]
    return f"| [{name}]({url}) | {len(rows)} | {filled} | {how} | {seconds:.0f} s |"


if __name__ == "__main__":
    for name in sys.argv[1:] or PAGES:  # one at a time, so that the seconds mean something
        print(collect(name), flush=True)
