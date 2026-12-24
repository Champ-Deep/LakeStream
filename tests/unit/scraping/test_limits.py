"""A page is cut before it takes the parser minutes."""

import time

import pytest
from selectolax.parser import HTMLParser

from src.scraping.parser.limits import MAX_CHARS, bounded


@pytest.mark.parametrize("part", ["<div>", "<b><i>", "<b><p>", "<ul><li>x", "<table><tr><td>",
                                  "<svg><g>", "<li>", "<p>", "<a href=x>", "<font><div></font>"])
def test_a_page_of_open_tags_is_parsed_quickly(part):
    start = time.perf_counter()
    HTMLParser(bounded(part * (3_000_000 // len(part))))
    assert time.perf_counter() - start < 5


def test_ordinary_pages_stay_whole():
    page = "<ul>" + "<li><div><p>One<br><b>Two</b><img src=x></div>" * 20_000 + "</ul>"
    assert bounded(page) == page
    assert bounded("") == "" and len(bounded("x" * (MAX_CHARS + 5))) == MAX_CHARS
    assert bounded("Start " + "<div>" * 9_000).startswith("Start <div>")
