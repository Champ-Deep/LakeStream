"""A task in, columns and places to look out, for a person to check. Nothing is stored.

When the task holds the address of a page, that page is read first. Then the columns are
the ones that it has, each with a value from it, and nobody has to know them beforehand.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import structlog

from src.datalayer import extract, mapping, model, service
from src.datalayer.cache import clean
from src.datalayer.errors import ApiError
from src.utils.egress import ResolveError, UnsafeURLError, ensure_safe_url

log = structlog.get_logger()

LOOK_SECONDS = 30
_ADDRESS = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)
_TEXT = {"type": "string", "maxLength": 200}
_UNUSABLE = ("The language model gave no usable plan. Try again, or give the columns and the "
             "pages yourself.")


def addresses(task: str) -> list[str]:
    """The addresses in a task, without the punctuation of the sentence around them."""
    found = []
    for url in _ADDRESS.findall(task):
        try:
            url = re.sub(r"[.,;:!?)\]}']+$", "", url)
            if urlsplit(url).hostname:
                found.append(service.normalise_url(url))
        except ValueError:
            pass
    return list(dict.fromkeys(found))


async def plan(task: str) -> dict[str, Any]:
    if not model.configured():
        log.warning("data_layer_has_no_model", hint="Set DATA_LAYER_MODEL_URL.")
        raise ApiError("unavailable", "Collecting is not available right now")
    urls = addresses(task)
    looked, page = await _look(urls[0]) if urls else (None, None)
    try:
        got = await _from_page(task, page) if page else None
        got = got or await _from_words(task)
    except (model.ModelError, KeyError, TypeError, ValueError) as e:
        raise ApiError("unavailable", _UNUSABLE, retry_after=30) from e
    if looked and not looked["problem"] and got.get("rows") is None:
        looked["problem"] = "no_rows"
    return clean({
        "name": " ".join(str(got["name"]).split())[:120] or task[:120], "task": task,
        "columns": got["columns"],
        # Whoever names the pages wants those pages, not what a search finds.
        "searches": [] if urls else got["searches"], "urls": urls,
        "one_row_per_page": got["one_row_per_page"] is True,
        "open_rows": got.get("open_rows", False),
        "looked_at": looked and looked | {
            "rows": got.get("rows") or 0, "examples": got.get("examples") or {}}})


def _columns(given: list[dict[str, Any]]) -> list[dict[str, str]]:
    columns: dict[str, dict[str, str]] = {}
    for column in given[:20]:
        name = " ".join(str(column["name"]).replace("_", " ").split())[:60]
        if name:
            columns.setdefault(name.lower(), {
                "name": name, "description": str(column.get("description") or "")[:300].strip()})
    if not columns:
        raise ValueError
    return list(columns.values())


async def _from_words(task: str) -> dict[str, Any]:
    got = await model.ask(
        "You plan how to build a table from public web pages. The first column names what "
        "each row is about. Use short, plain column names with 1 to 3 words, and only columns "
        "that the task asks for or clearly needs. Write 1 to 5 web searches that find pages "
        "that hold the answers. Put a year in a search only when the task has one. When a row "
        "belongs to something, such as a plan to its company, that is a column too. "
        "one_row_per_page is true only when each page is about one single thing, such as one "
        "company's own site. It is false when a page can list many, and always when the task "
        "asks for every or all things on a page or site.",
        f"Today is {datetime.now(UTC):%d %B %Y}.\nTask: {task}",
        {"type": "object", "additionalProperties": False,
         "required": ["name", "columns", "searches", "one_row_per_page"],
         "properties": {
             "name": {"type": "string", "maxLength": 80},
             "columns": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                 "type": "object", "additionalProperties": False,
                 "required": ["name", "description"],
                 "properties": {"name": {"type": "string", "maxLength": 60},
                                "description": _TEXT}}},
             "searches": {"type": "array", "minItems": 1, "maxItems": 5, "items": _TEXT},
             "one_row_per_page": {"type": "boolean"}}}, 1_500)
    searches = list(dict.fromkeys(
        q for s in got["searches"] if len(q := " ".join(str(s).split())[:400]) > 1))[:10]
    if not searches:
        raise ValueError
    return got | {"columns": _columns(got["columns"]), "searches": searches}


async def _look(url: str) -> tuple[dict[str, Any], extract.Page | None]:
    """The page that the task names, and what is wrong with it, if anything."""
    try:
        await ensure_safe_url(url)
    except ResolveError:
        pass  # the fetch says unreachable
    except (UnsafeURLError, ValueError):
        return {"url": url, "problem": "not_public"}, None
    seen = await service.read_and_count(url, LOOK_SECONDS)
    if seen["problem"] and not (seen["problem"] == "no_text" and seen["html"]):
        return {"url": url, "problem": seen["problem"]}, None
    try:
        return {"url": url, "problem": None}, await asyncio.to_thread(
            extract.read, seen["html"], url)
    except Exception as e:  # one odd page must not cost the plan
        log.warning("data_layer_page_unreadable", error=type(e).__name__)
        return {"url": url, "problem": "unreadable"}, None


def _names_columns(asked: str) -> bool:
    """Whether a task says what to know about each row, as in "title and price of every book"."""
    return bool(re.search(r"[:,;]|\b(and|with|und|y|et|e)\b", asked, re.IGNORECASE))


def _useful(group: extract.Group) -> list[str]:
    """The keys that say something about a row: no buttons, and nothing said a second time."""
    seen, keys, more = [], [], mapping.buttons(group)
    words = [k for k in group.keys if "@" not in k]
    for key in group.keys:
        rows = [r for r in group.rows if key in r]
        values = [r[key].value for r in rows]
        if "@href" in key or key in more or mapping.is_button(values[0]):
            continue
        # "View bio" in every row.
        if len(values) >= mapping.MANY and len(set(values)) == 1 and re.search(
                r"> (a|button)[^ >]*( #\d+)?$", key):
            continue
        # The text of a picture, or a line that holds several other values, says them again.
        inner = [k for k in words if k != key and sum(
            k in r and r[k].value != r[key].value and _within(r[k].value, r[key].value)
            for r in rows) >= 0.8 * len(rows)]
        bare = [re.sub(r"^\W+|\W+$", "", v) if re.search(r"\w", v) else v for v in values]
        if bare in seen or len(inner) >= (1 if "@" in key else 2):
            continue
        seen.append(bare)
        keys.append(key)
    return keys[:15]


def _within(short: str, long: str) -> bool:
    short = re.sub(r"\W*(\.\.\.|…)$", "", short).lower()
    return len(short) > 2 and short in long.lower()


def _apart(groups: list[extract.Group]) -> list[extract.Group]:
    """Without the sections of a longer list, which say the same as its entries."""
    said = [{c.value for r in g.rows for c in r.values()} for g in groups]
    return [g for g, mine in zip(groups, said, strict=True) if not any(
        len(other.rows) > len(g.rows) and len(mine & its) >= 0.8 * len(mine)
        for other, its in zip(groups, said, strict=True))]


def _glance(groups: list[extract.Group]) -> str:
    """Enough of each part to tell them apart. The whole of them takes a small model a minute."""
    lines = []
    for g, group in enumerate(groups):
        lines.append(f"PART {g}: {group.kind}, {len(group.rows)} rows")
        for key in _useful(group)[:6]:
            samples = [r[key].value[:50] for r in group.rows if key in r][:2]
            lines.append(f"  [{key[-40:]}] {' / '.join(samples)}")
    return "\n".join(lines)


async def _from_page(task: str, page: extract.Page) -> dict[str, Any] | None:
    """Columns that the page has, or None when it has nothing that the task is about."""
    asked = _ADDRESS.sub(" ", task).strip(" .,:;")
    groups = _apart([g for g in page.groups if len(g.rows) >= mapping.MANY
                     and not mapping.is_pieces(g, page)])
    facts: mapping.Row = {}
    for one in page.one:
        facts = one.rows[0] | facts
    if facts:
        groups.append(extract.Group("facts about the page's one subject", [facts]))
    if not groups:
        return None
    title = next((facts[k].value for k in ("page title", "main heading") if k in facts), "")
    if _names_columns(asked):
        return await _asked_for(task, groups, page, bool(facts))

    part = 0
    if len(groups) > 1:
        part = (await model.ask(
            "You find the table that a person wants from a web page. " + mapping.PAGE_RULE
            + " Answer with the number of the part whose rows are what the person wants. When "
            "they do not say, it is what the page is there for, and never its menu, its filters "
            "or its footer. The facts about one subject are right only when the page is about "
            "one single thing and not a list.",
            f"The person wants: {asked or 'the table on this page'}\n\n<page>\n"
            + _glance(groups) + "\n</page>",
            {"type": "object", "additionalProperties": False, "required": ["part"],
             "properties": {"part": {"type": "integer", "minimum": 0,
                                     "maximum": len(groups) - 1}}}, 20))["part"]
    group = groups[part]
    keys = _useful(group)
    if not keys:
        return None
    names, first = await _named(asked, group, keys)
    picked: dict[str, str] = {}
    for i in sorted(range(len(keys)), key=lambda i: i != first):
        name = names[i]
        if name.strip() and name.lower() not in map(str.lower, picked):
            picked[name] = keys[i]
    if not names[first]:
        return None
    if f"{keys[first]} @href" in group.keys and "link" not in map(str.lower, picked):
        picked["Link"] = f"{keys[first]} @href"
    # A table can have columns that a script fills in. The browser reads them later.
    blank = [n for n in group.blank if len(n) <= 60 and not re.match(r"column \d", n)]
    names = list(picked) + [n for n in blank if n.lower() not in map(str.lower, picked)]
    return _seen(title, [{"name": n} for n in names], picked, group, page,
                 one=group.kind.startswith("facts"))


async def _named(asked: str, group: extract.Group, keys: list[str]) -> tuple[list[str], int]:
    """A name for each key, and which of them names the row."""
    if group.kind == "table" and not any(re.match(r"column \d", k) for k in keys):
        # It says itself what its columns are.
        names = ["Section" if k == extract.ABOVE else k[:60] for k in keys]
        return names, 0
    lines = []
    for i, key in enumerate(keys):
        samples = [r[key].value[:80] for r in group.rows if key in r][:3]
        lines.append(f"{i} [{key[-60:]}] {' / '.join(samples)}")
    got = await model.ask(
        "You name the columns of a table that was found on a web page. " + mapping.PAGE_RULE
        + " Each numbered line is one column with the values of its first rows. Give every "
        "number a short, plain name of 1 to 3 words that says what its values are, or an empty "
        "name when nobody would want that column. Also give the number of the column that names "
        "each row, such as a person, a product or a title, and never a rank or a date.",
        f"The person wants: {asked or 'the table on this page'}\n\n<page>\n"
        + "\n".join(lines) + "\n</page>",
        {"type": "object", "additionalProperties": False,
         "required": [*map(str, range(len(keys))), "names_row"],
         "properties": {str(i): {"type": "string", "maxLength": 40} for i in range(len(keys))} | {
             "names_row": {"type": "integer", "minimum": 0, "maximum": len(keys) - 1}}},
        30 + 15 * len(keys))
    return [" ".join(str(got[str(i)]).replace("_", " ").split())[:60]
            for i in range(len(keys))], got["names_row"]


async def _asked_for(task: str, groups: list[extract.Group], page: extract.Page,
                     facts: bool) -> dict[str, Any] | None:
    """The columns that the person names, and which of them this page has."""
    got = await model.ask(
        "A person asks for a table. Give it a short name and list its columns. The first column "
        "names what each row is about. Use short, plain column names with 1 to 3 words, in "
        "the person's own words, and only columns that the person asks for.", f"Task: {task}",
        {"type": "object", "additionalProperties": False, "required": ["name", "columns"],
         "properties": {
             "name": {"type": "string", "maxLength": 80},
             "columns": {"type": "array", "minItems": 1, "maxItems": 12,
                         "items": {"type": "string", "maxLength": 60}}}}, 300)
    columns = _columns([{"name": n} for n in got["columns"]])
    names, job = [c["name"] for c in columns], mapping.Job(task, columns, False)
    part, picked = await mapping.choose(job, names, groups)
    if part < 0 and len(names) > 1:
        part, picked = await mapping.names_first(job, names, groups)
    if part < 0 or names[0] not in picked:
        return None
    return _seen(got["name"], columns, picked, groups[part], page,
                 one=facts and part == len(groups) - 1)


def _seen(name: str, columns: list[dict[str, Any]], picked: dict[str, str],
          group: extract.Group, page: extract.Page, one: bool) -> dict[str, Any]:
    columns = _columns(columns)
    first = columns[0]["name"]
    rows = [r for r in group.rows if picked[first] in r]
    own = mapping.OwnPages(page)
    return {
        "name": name, "columns": columns, "searches": [], "one_row_per_page": one,
        "rows": len(rows),
        "examples": {n: next(r[k] for r in group.rows if k in r).value[:120]
                     for n, k in picked.items()},
        # What the list does not show may stand on the page behind each row.
        "open_rows": not one and any(
            c["name"] not in picked and c["name"] not in group.blank for c in columns) and any(
            own.of({"": r[picked[first]]}, "") for r in rows[:3])}
