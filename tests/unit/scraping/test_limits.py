"""A page is cut before it takes the parser minutes."""

import re

import pytest

from src.scraping.parser import limits
from src.scraping.parser.limits import MAX_CHARS, MAX_DEPTH, bounded, first_tags


@pytest.mark.parametrize("part", [
    "<div>", "<b><i>", "<ul><li>x", "<table><tr><td>", "<svg><g>", "<font><div></font>",
    "<optgroup>",
    # An end tag that closes nothing, because its tag is not open or because it is not a tag.
    "<div></span>", "<div></x>", "<div><!--</div>-->", '<div title="</div>">',
    "<div><script></div></script>", "<div><script><!--<script></script></div>--></script>",
])
async def test_a_page_that_goes_too_deep_is_cut(part):
    page = "Start " + part * 9_000
    cut = await bounded(page)
    assert cut == first_tags(page) and len(cut) < len(page) / 2 + 10
    assert cut.startswith("Start <") and len(re.findall("<[a-z]", cut)) == MAX_DEPTH


@pytest.mark.parametrize("start", ["<svg>", "<math>"])
async def test_tags_that_only_nest_inside_a_drawing_count_too(start):
    for part in ("<path>", "<link>", "<td>"):
        page = start + part * 9_000
        assert await bounded(page) == start + part * (MAX_DEPTH - 1)


@pytest.mark.parametrize("part", ["<li>", "<p>", "<br>", "<b><p>", "<a href=x>One</a>", "</div>",
                                  "<li><div><p>One<br><b>Two</b><img src=x></div>",
                                  "<div><!-- </div> --><script>'</div>'</script></div>"])
async def test_ordinary_pages_stay_whole(part):
    page = "<ul>" + part * 20_000 + "</ul>"
    assert await bounded(page) == page


async def test_a_page_has_a_longest_length():
    assert await bounded("") == ""
    assert len(await bounded("x" * (MAX_CHARS + 5))) == MAX_CHARS


async def test_a_page_that_is_slow_to_parse_is_cut(monkeypatch):
    monkeypatch.setattr(limits, "PARSE_SECONDS", 0.0)
    page = "<p>One</p>" * 20_000
    assert await bounded(page) == first_tags(page)


async def test_a_page_that_takes_too_long_to_try_is_cut(monkeypatch):
    monkeypatch.setattr(limits, "TRY_SECONDS", 0.001)
    page = "<p>One</p>" * 20_000
    assert await bounded(page) == first_tags(page) == "<p>One</p>" * MAX_DEPTH
