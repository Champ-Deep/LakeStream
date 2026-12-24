# What comes back when you ask for a table

Eighteen public pages, asked one after the other on 24 December 2026. LakeStream got the address, one
sentence and the names of the columns. Nobody told it where on the page to look.

**770 rows came back, from all 18 pages.** Every column is filled in every row, except for the prices of
three Salesforce plans, which show no single price.

| Page | Rows | Columns asked for | Filled | How it was read | Time |
| --- | --- | --- | --- | --- | --- |
| [node](https://nodejs.org/en/about/previous-releases) | 25 | Version, Codename, First released, Status | all | direct | 10 s |
| [oracle-prices](https://www.oracle.com/cloud/price-list/) | 200 | Service, Unit price, Metric | all | browser | 16 s |
| [oracle-leaders](https://www.oracle.com/corporate/executives/) | 25 | Name, Job title | all | direct | 9 s |
| [salesforce-leaders](https://www.salesforce.com/company/leadership/) | 23 | Name, Role | all | direct | 8 s |
| [salesforce-prices](https://www.salesforce.com/sales/pricing/) | 8 | Plan, Price, Description | Price in 5, the others in all | direct | 11 s |
| [nike](https://www.nike.com/w/mens-shoes-nik1zy7ok) | 24 | Shoe, Category, Price | all | direct | 10 s |
| [books](https://books.toscrape.com/) | 20 | Title, Price, Link | all | direct | 9 s |
| [one-book](https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html) | 1 | Title, UPC, Price without tax, Tax, Number of reviews | all | direct | 20 s |
| [pypi](https://pypi.org/project/httpx/) | 1 | Package, Version, Licence, Author, Python version | all | direct | 29 s |
| [pub.dev](https://pub.dev/packages) | 10 | Package, Description, Likes, Version | all | direct | 10 s |
| [hex.pm](https://hex.pm/packages) | 30 | Package, Version, Downloads | all | direct | 9 s |
| [packagist](https://packagist.org/explore/popular) | 15 | Package, Description, Installs | all | direct | 13 s |
| [rubygems](https://rubygems.org/stats) | 10 | Gem, Downloads | all | direct | 66 s |
| [github](https://github.com/trending) | 18 | Repository, Description, Language, Stars | all | direct | 52 s |
| [hacker-news](https://news.ycombinator.com/) | 30 | Title, Points, Author | all | direct | 28 s |
| [jobs](https://news.ycombinator.com/jobs) | 29 | Company, Job, Link | all | direct | 137 s |
| [terraform](https://releases.hashicorp.com/terraform/) | 200 | Version, Link | all | direct | 8 s |
| [kafka](https://archive.apache.org/dist/kafka/) | 101 | Release, Date | all | direct | 11 s |

"Direct" is a plain request. "Browser" means that a script fills in part of the page. Oracle's price list
is one: a plain request gets the table with empty prices. LakeStream notices that a column you asked for is empty and
reads the page once more in a browser.

## What to know before you use these numbers

- **Filled is not the same as right.** A value has to stand on the page, or it is dropped, but it can still
  come from the wrong place. We looked at rows from each table and compared some counts with the page. We did not check
  all 770 rows by hand.
- **Two small misses.** The page with jobs lists 30, and 29 came back. The Kafka folder also holds a loose file,
  and that file came back as if it were a release.
- **These pages helped us.** We found and fixed mistakes with them, so expect less on a page that nobody has tried.
  If yours comes out wrong, please open an issue with its address.
- **At most 200 rows were asked for.** Oracle's and Terraform's pages have more.
- **A small model on a small machine.** Qwen 3.5 with 4 billion parameters, on four processor cores and no
  graphics card. It chooses which part of the page belongs to which column. The longer times are mostly
  the model reading, and the machine had other work to do during part of the run.
- **Only the first page** of each list was read.

Protected sites are another question: [how many of them open](benchmark.md).

## Run it yourself

Start the service as [DATA_LAYER.md](DATA_LAYER.md) says, and make a key with `datasets:read` and
`datasets:write`. Then:

```bash
DATA_LAYER=http://127.0.0.1:8090 DATA_LAYER_KEY=... python benchmarks/tables_bench.py
```

The pages are in [tables_bench.py](../benchmarks/tables_bench.py). Add your own, and please read them at walking pace.
