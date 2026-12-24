"""Converting a page never holds up the rest of the service."""

import asyncio
import time

import pytest

from src.scraping.parser import markdown
from src.scraping.parser.markdown import LARGE_CHARS, html_to_markdown, markdown_of

ROW = "<h2>Caf\u00e9 \u2615</h2><p>One <b>two</b> <a href='https://example.com/'>three</a></p>"


@pytest.mark.parametrize("rows", [1, 3_000])
async def test_a_page_reads_the_same_whatever_its_size(rows):
    page = ROW * rows
    assert (len(page) > LARGE_CHARS) == (rows > 1)
    assert await markdown_of(page) == html_to_markdown(page, find_main=False)


async def test_a_page_that_takes_too_long_comes_as_plain_text(monkeypatch):
    monkeypatch.setattr(markdown, "CONVERT_SECONDS", 0.01)
    text = await markdown_of("<style>x</style>" + ROW * 3_000)
    assert text.startswith("Caf\u00e9 \u2615\nOne\ntwo\n") and text.count("three") == 3_000


async def test_other_work_goes_on_meanwhile():
    longest, done = 0.0, False

    async def beat():
        nonlocal longest
        while not done:
            start = time.perf_counter()
            await asyncio.sleep(0.01)
            longest = max(longest, time.perf_counter() - start)

    beating = asyncio.create_task(beat())
    await asyncio.sleep(0)
    await markdown_of("<table>" + "<tr><td>One<td>Two</tr>" * 30_000 + "</table>")
    done = True
    await beating
    assert longest < 0.5
