# Get data from a website into Excel

This guide turns a shop's product list into a spreadsheet, without code. It uses
[books.toscrape.com](https://books.toscrape.com), a site made for practice, so you can follow every
step. You need LakeStream running with [the Collect screen](../DATA_LAYER.md#the-collect-screen).

## If the page has one plain table

You may not need LakeStream. In Excel for Windows, open **Data**, then **From Web**, and paste the
address. That works well for a single table that is part of the page. It gets hard when the list
goes on over many pages, when it is made of cards instead of a table, or when the site builds the
page with scripts.

## 1. Say what you want

Open **Collect** and write what each row is, and what you want to know about it:

> Every book on https://books.toscrape.com: title, price and whether it is in stock

Then select **Make a plan**. If you do not know which columns a page has, paste only its address:
LakeStream looks at the page and suggests them.

![The Collect screen with a box for the question](../images/collect-ask.jpg)

## 2. Check the plan

LakeStream shows the columns, the pages it starts from and its limits. Below each column
stands what the page has in its first row, so you can see that it is the right one. The first column names what a row is about. For this site, set **Most pages** to 5: each page
has 20 books. **Go on to the next page of a list** is on already.

![The plan with three columns, the page to read and the limits](../images/collect-plan.jpg)

Select **Start collecting**. In our test, 100 books from 5 pages took about half a minute after the start.

### When the list does not say everything

The list has the title and the price of a book. Its UPC and description stand only on the book's own
page. Add those columns and tick **Open the page behind each row**: LakeStream reads the list, then
opens the page of each book and fills what is still empty. What the list said stays as it was.

If you leave the box empty and the table comes back with gaps, the result says how many rows have a page of
their own, and **Open these pages** brings you back to the plan with the box ticked.

Each book is one more page to read, so set **Most pages** above **Most rows**. The limits start at 50
rows and 60 pages. On a site that needs the language model for each page, a page can take
from a few seconds to a minute.

## 3. Check a few values

Select a price. You see the words it was read from and the page, which is the book's own page for
values that came from there. Do this for a few rows in different
places before you use the table. LakeStream drops values that are not on the page, but it can still
take one from the wrong column.

![A price with the words around it on the page](../images/source.jpg)

## 4. Open it in Excel

Select **Download for Excel** and open the file. The sheet **Rows** has your columns, the page and
when it was read. Prices and amounts are numbers, so you can sort and add them up. When one value in
a column is not surely a number, such as "Ask us" or prices in two currencies, the whole column
stays as text.

The sheet **Sources** has every value once more as the page writes it, with the words around it.
**CSV** gives the same as plain text for other programs.

## 5. Keep it up to date

Choose **Every day**, **Every week** or **Every month** under **Keep this up to date**. The same pages are read
again, and **Changes** lists what is new, changed or gone, with the old and the new value. The next
**Download for Excel** has the latest rows.

![The list of changes with old and new prices](../images/collect-changes.jpg)

The practice site never changes, so for this picture we altered three of the stored rows first.

## When it does not work

| What you see under **Pages** | What to do |
| --- | --- |
| The site does not let us read it | The site refuses programs. Look for the same data on another site, or ask its owner. |
| Nothing on it fits your columns | Give the address of the list itself, not the home page, or use the words the page uses. |
| It is about something else than the row that leads to it | The link led to another page, such as a sign-in page. The row keeps its other values. |
| Reading pages like this is not available right now | The server has no language model. Its admin can connect one. |

Before you collect from a site, read its terms. Lists with people's names and addresses fall under
privacy law in many countries.
