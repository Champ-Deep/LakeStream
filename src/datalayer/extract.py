"""Turn one page into rows without a model, and check a model's answer against the page.

A page is read into *groups*: a table, a list of blocks that look alike, or the data a
page carries for search engines. A group has rows, and each row has values under keys such
as ``h3 > a``. Something else decides which key answers which column (``dataset_runner``);
the values themselves always come from here, so they are always the page's own words.

Nothing here does any I/O. Page text is content, never instructions.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from selectolax.parser import HTMLParser, Node

MAX_KEYS = 30
MAX_GROUPS = 6
MAX_VALUE = 1_000
MAX_QUOTE = 400
MAX_BLOCKS = 1_000
_NOISE = "script, style, noscript, template, svg, iframe, nav, footer, dialog, form select"
# Attributes that say something a reader of the page can also see or follow.
_ATTRIBUTES = {"a": ("href", "title"), "img": ("alt",), "time": ("datetime",),
               "data": ("value",), "meter": ("value",), "abbr": ("title",)}
_NEXT_WORDS = {"next", "next page", "older", "older posts", "more", "more results", "›", "»", "→",
               "next ›", "next »", "next →", "next >", ">"}


@dataclass(frozen=True)
class Cell:
    value: str
    quote: str


@dataclass
class Group:
    kind: str  # table, list, facts or page_data
    rows: list[dict[str, Cell]] = field(default_factory=list)

    @property
    def keys(self) -> list[str]:
        """Keys that a fair share of the rows have, most common first."""
        seen = Counter(k for row in self.rows for k in row)
        enough = max(1, len(self.rows) * 0.2)
        order = {k: i for i, k in enumerate(dict.fromkeys(k for r in self.rows for k in r))}
        return sorted((k for k, n in seen.items() if n >= enough), key=order.__getitem__)[:MAX_KEYS]


def squeeze(text: str | None) -> str:
    return " ".join((text or "").split())


def _cut(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def _own_text(node: Node) -> str:
    return squeeze(node.text(deep=False, separator=" "))


def _all_text(node: Node) -> str:
    return squeeze(node.text(deep=True, separator=" "))


def _signature(node: Node) -> str:
    """Tag and first class. Later classes are often states such as ``active`` or ``odd``."""
    classes = (node.attributes.get("class") or "").split()
    return f"{node.tag}.{classes[0]}" if classes else node.tag


def _children(node: Node) -> list[Node]:
    return [c for c in node.iter() if c.tag and not c.tag.startswith("-")]


def _link(value: str, base: str) -> str | None:
    try:
        url = urljoin(base, value.strip())
        return url if urlsplit(url).scheme in ("http", "https") else None
    except ValueError:
        return None


def _attributes(node: Node, base: str) -> dict[str, tuple[str, str]]:
    """{attribute: (value, quote)} for the few attributes worth reading."""
    out = {}
    for name in _ATTRIBUTES.get(node.tag, ()):
        value = squeeze(node.attributes.get(name))
        if not value:
            continue
        if name == "href":
            url = _link(value, base)
            if url is None:
                continue
            out[name] = (url, squeeze(f"{_cut(_all_text(node), 200)} ({url})"))
        else:
            out[name] = (value, value)
    return out


def _fields(block: Node, base: str) -> dict[str, Cell]:
    """Every piece of text in a block, under the path that leads to it."""
    quote = _cut(_all_text(block), MAX_QUOTE)
    out: dict[str, Cell] = {}

    def put(key: str, value: str, said: str = quote) -> None:
        if len(value) > MAX_VALUE or len(out) >= MAX_KEYS * 2:
            return
        n, name = 1, key
        while name in out:
            n += 1
            name = f"{key} #{n}"
        # A long block is cut, so the value itself is quoted when the cut lost it.
        out[name] = Cell(value, _cut(said if value in said else value, MAX_QUOTE))

    def walk(node: Node, path: tuple[str, ...], depth: int) -> None:
        name = " > ".join(path[-3:]) or "text"
        if own := _own_text(node):
            whole = _all_text(node)
            put(name, whole if len(whole) <= MAX_VALUE else own)
        for attribute, (value, said) in _attributes(node, base).items():
            put(f"{name} @{attribute}", value, said)
        if depth < 12:
            for child in _children(node):
                walk(child, (*path, _signature(child)), depth + 1)

    walk(block, (), 0)
    return out


def _blocks(nodes: list[Node], order: dict[int, int], claimed: set[int]) -> list[list[Node]]:
    """Each node, with the siblings up to the next one where they clearly belong to it.

    That is a heading and what stands under it, or a pattern that repeats exactly, such as
    a table row and a row of small print. The pattern counts from its first part only:
    from the second part, each row would be joined with the start of the next one. A plain
    row in front can hide which part is first, so the pattern has to end on a whole block,
    and a part with no class does not lead one that has it.
    """
    places = [order[n.mem_id] for n in nodes]
    gaps = {b - a for a, b in zip(places, places[1:], strict=False)}
    heading = re.fullmatch(r"h[1-6]", nodes[0].tag) is not None
    siblings = _children(nodes[0].parent)
    size = max(gaps, default=1)
    if len(nodes) < 3 or size == 1 or claimed & set(places) or not (
            heading or len(gaps) == 1 and places[-1] + size <= len(siblings)
            and (nodes[0].attributes.get("class")
                 or not any(s.attributes.get("class") for s in siblings))):
        return [[n] for n in nodes]
    ends = [*places[1:], places[-1] + size]
    blocks = [siblings[a:min(b, a + 8)] for a, b in zip(places, ends, strict=True)]
    claimed.update(i for a, b in zip(places, ends, strict=True) for i in range(a, b))
    return blocks


def _block_fields(block: list[Node], base: str) -> dict[str, Cell]:
    if len(block) == 1:
        return _fields(block[0], base)
    out: dict[str, Cell] = {}
    quote = _cut(squeeze(" ".join(_all_text(n) for n in block)), MAX_QUOTE)
    for i, node in enumerate(block):
        for key, cell in _fields(node, base).items():
            said = quote if "@" not in key and cell.value in quote else cell.quote
            out[f"{key} (part {i + 1})" if i else key] = Cell(cell.value, said)
    return out


def _lists(tree: HTMLParser, base: str) -> list[Group]:
    """Blocks with the same parent, tag and class: search results, cards, directory entries."""
    # Cards of one kind often stand in several grids, one for each heading.
    found: dict[tuple[str, str], list[list[list[Node]]]] = {}
    for parent in tree.css("body, body *"):
        children = _children(parent)
        alike: dict[str, list[Node]] = {}
        for child in children:
            alike.setdefault(_signature(child), []).append(child)
        order = {c.mem_id: i for i, c in enumerate(children)}
        claimed: set[int] = set()
        for name, nodes in alike.items():
            if nodes[0].tag not in ("br", "hr", "option", "p", "td", "th", "head"):
                found.setdefault((_signature(parent), name), []).append(
                    _blocks(nodes[:MAX_BLOCKS], order, claimed))
    sized = []
    for parts in found.values():
        blocks = [b for part in parts for b in part][:MAX_BLOCKS]
        if len(blocks) < 3 or max(len(part) for part in parts) < 2:
            continue
        sizes = sorted(sum(len(_all_text(n)) for n in b) for b in blocks)
        if sizes[len(sizes) // 2] >= 12:
            sized.append((sum(sizes), blocks))
    sized.sort(key=lambda s: -s[0])
    groups = []
    for _, blocks in sized[:MAX_GROUPS * 2]:
        group = Group("list", [f for b in blocks if (f := _block_fields(b, base))])
        if len(group.rows) >= 3 and group.keys:
            groups.append(group)
    # A block that says the same things again and again is a section around the real blocks.
    return sorted(groups, key=lambda g: sum(" #" in k for k in g.keys) * 3 > len(g.keys))


def _tables(tree: HTMLParser, base: str) -> list[Group]:
    groups = []
    for table in tree.css("table"):
        if table.css_first("table table"):
            continue  # a table that only lays out the page
        rows = [[c for c in _children(tr) if c.tag in ("td", "th")] for tr in table.css("tr")]
        rows = [r for r in rows if r]
        if len(rows) < 2:
            continue
        if all(len(r) == 2 and r[0].tag == "th" and r[1].tag == "td" for r in rows):
            groups.append(_facts([(r[0], r[1]) for r in rows], base))
            continue
        head = rows[0] if all(c.tag == "th" for c in rows[0]) or table.css_first("thead") else None
        if head is None or len(head) < 2:
            continue
        names = [_all_text(c) or f"column {i + 1}" for i, c in enumerate(head)]
        group = Group("table")
        for cells in rows[1:MAX_BLOCKS]:
            quote = _cut(" | ".join(_all_text(c) for c in cells), MAX_QUOTE)
            row: dict[str, Cell] = {}
            for name, cell in zip(names, cells, strict=False):
                if value := _cut(_all_text(cell), MAX_VALUE):
                    row[name] = Cell(value, quote if value in quote else _cut(value, MAX_QUOTE))
                link = cell.css_first("a[href]")
                if link and (href := _attributes(link, base).get("href")):
                    row[f"{name} @href"] = Cell(*href)
            if row:
                group.rows.append(row)
        if group.rows:
            groups.append(group)
    return groups


def _facts(pairs: list[tuple[Node, Node]], base: str) -> Group:
    row: dict[str, Cell] = {}
    for name_node, value_node in pairs:
        name, value = _all_text(name_node).rstrip(":"), _all_text(value_node)
        if name and value and len(name) <= 80:
            row.setdefault(name, Cell(_cut(value, MAX_VALUE), _cut(f"{name}: {value}", MAX_QUOTE)))
            link = value_node.css_first("a[href]")
            if link and (href := _attributes(link, base).get("href")):
                row.setdefault(f"{name} @href", Cell(*href))
    return Group("facts", [row] if row else [])


def _definition_lists(tree: HTMLParser, base: str) -> list[Group]:
    groups = []
    for dl in tree.css("dl"):
        pairs, name = [], None
        for node in (n for c in _children(dl) for n in ([c] if c.tag != "div" else _children(c))):
            if node.tag == "dt":
                name = node
            elif node.tag == "dd" and name is not None:
                pairs.append((name, node))
                name = None
        if len(pairs) >= 2:
            groups.append(_facts(pairs, base))
    return [g for g in groups if g.rows]


# --- the data a page carries for search engines (JSON-LD) ---------------------------


def _flat(thing: Any, base: str, path: str = "", depth: int = 0) -> dict[str, Cell]:
    out: dict[str, Cell] = {}
    if isinstance(thing, dict) and depth < 4:
        for key, value in thing.items():
            if not str(key).startswith("@"):
                out |= _flat(value, base, f"{path}.{key}" if path else str(key), depth + 1)
    elif isinstance(thing, list) and thing:
        if all(isinstance(v, (str, int, float)) for v in thing):
            thing = ", ".join(str(v) for v in thing[:20])
        else:
            return _flat(thing[0], base, path, depth + 1)
    if isinstance(thing, (str, int, float)) and not isinstance(thing, bool) and path:
        value = squeeze(re.sub(r"<[^>]+>", " ", str(thing)))
        if path.rsplit(".", 1)[-1] in ("url", "sameAs") and (url := _link(value, base)):
            value = url
        if value:
            value = _cut(value, MAX_VALUE)
            out[path] = Cell(value, _cut(f"{path}: {value}", MAX_QUOTE))
    return out


def _page_data(tree: HTMLParser, base: str) -> list[Group]:
    by_type: dict[str, list[dict[str, Cell]]] = {}

    def visit(thing: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(thing, list):
            for part in thing[:MAX_BLOCKS]:
                visit(part, depth + 1)
        elif isinstance(thing, dict):
            name = thing.get("@type")
            name = str(name[0] if isinstance(name, list) and name else name or "")
            if name in ("BreadcrumbList", "WebSite", "SearchAction", "ImageObject"):
                return
            if name == "ListItem" and isinstance(thing.get("item"), dict):
                visit(thing["item"], depth + 1)
                return
            if name and name != "ItemList" and (row := _flat(thing, base)):
                by_type.setdefault(name, []).append(row)
            for key in ("@graph", "itemListElement", "mainEntity"):
                visit(thing.get(key), depth + 1)

    for script in tree.css('script[type="application/ld+json"]'):
        try:
            visit(json.loads(script.text(deep=True), strict=False))
        except (ValueError, RecursionError):
            continue
    return [Group("page_data", rows) for rows in by_type.values()]


# --- a whole page -------------------------------------------------------------------


@dataclass
class Page:
    groups: list[Group]
    one: Group  # everything that is said once on the page, as a single row
    next_url: str | None


def read(html: str, url: str) -> Page:
    """Everything on a page that already looks like data."""
    tree = HTMLParser(html)
    base_tag = tree.css_first("base[href]")
    base = (_link(base_tag.attributes.get("href") or "", url) if base_tag else None) or url
    next_url = _next_link(tree, base, url)
    data = _page_data(tree, base)
    single: dict[str, Cell] = {}
    for tag, name in (("title", "page title"), ("h1", "main heading")):
        node = tree.css_first(tag)
        if node and (text := _all_text(node)):
            single[name] = Cell(_cut(text, MAX_VALUE), _cut(text, MAX_QUOTE))
    about = tree.css_first('meta[name="description"]')
    if about and (text := squeeze(about.attributes.get("content"))):
        single["page description"] = Cell(_cut(text, MAX_VALUE), _cut(text, MAX_QUOTE))

    for noise in tree.css(_NOISE):
        noise.decompose()
    facts = [g for g in _tables(tree, base) + _definition_lists(tree, base) if g.kind == "facts"]
    for group in facts + [g for g in data if len(g.rows) == 1]:
        for key, cell in group.rows[0].items():
            single.setdefault(key, cell)
    tables = [g for g in _tables(tree, base) if g.kind == "table"]
    many = [g for g in data if len(g.rows) > 1]
    groups = (many[:2] + tables[:3] + _lists(tree, base))[:MAX_GROUPS]
    return Page(groups, Group("facts", [single] if single else []), next_url)


def _next_link(tree: HTMLParser, base: str, url: str) -> str | None:
    """The next page of a list on the same site."""
    chosen = tree.css_first('link[rel~="next"][href], a[rel~="next"][href]')
    if chosen is None:
        for a in tree.css("a[href]"):
            label = squeeze(a.attributes.get("aria-label")).lower()
            if _all_text(a).lower() in _NEXT_WORDS or label in _NEXT_WORDS:
                chosen = a
    if chosen is None:
        return None
    to = _link(chosen.attributes.get("href") or "", base)
    if to is None or to.split("#")[0] == url.split("#")[0]:
        return None
    return to if urlsplit(to).netloc.lower() == urlsplit(url).netloc.lower() else None


# --- is this really on the page? ----------------------------------------------------


_SAME = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "−": "-",
                       "\u00a0": " ", "\u200b": None, "\u00ad": None})


def plain(text: str) -> str:
    """Text for reading and matching: no Markdown marks, images or link targets."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|~>])", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}(#{1,6}|>|[-*+])\s+", "", text)
    text = re.sub(r"(\*\*|__|`)", "", text)
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFC", text).translate(_SAME))


class Finder:
    """Finds a value in a page's text, whatever its spacing and capitals."""

    def __init__(self, text: str) -> None:
        self.text = text

    def places(self, value: str) -> list[tuple[int, int]]:
        words = plain(value).split()
        if not words or len(value) > MAX_VALUE:
            return []
        pattern = r"\s+".join(re.escape(w) for w in words)
        # "49" is not in "149", and "4" is not in "4.5" or "4,500".
        start = r"(?<![\w])(?<!\d[.,])" if words[0][0].isalnum() else ""
        end = r"(?![\w])(?![.,]\d)" if words[-1][-1].isalnum() else ""
        return [m.span() for m in re.finditer(start + pattern + end, self.text, re.IGNORECASE)]

    def cell(self, place: tuple[int, int]) -> Cell:
        """The words as the page has them, with the line around them as the proof."""
        start, end = place
        left = max(self.text.rfind("\n", 0, start) + 1, start - MAX_QUOTE // 2)
        line_end = self.text.find("\n", end)
        right = min(line_end if line_end >= 0 else len(self.text), end + MAX_QUOTE // 2)
        return Cell(squeeze(self.text[start:end]), _cut(squeeze(self.text[left:right]), MAX_VALUE))


# How far from the row's first value its other values may stand.
NEAR = 1_500


def ground(row: dict[str, Any], columns: list[str], finder: Finder,
           alone: bool) -> dict[str, Cell]:
    """Keep only the values that stand on the page.

    With several rows on a page, a value must also stand near the row's first value, or a
    price could be taken from the next product. ``alone`` is for a page about one thing.
    """
    found = {}
    for column in columns:
        value = row.get(column)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str) and (places := finder.places(value)):
            found[column] = places
    if not found or not alone and columns[0] not in found:
        return {}
    first = next(c for c in columns if c in found)
    others = [p for c, p in found.items() if c != first]

    def distance(anchor: tuple[int, int]) -> int:
        return sum(min(min(abs(p[0] - anchor[0]) for p in places), NEAR) for places in others)

    anchor = min(found[first], key=distance)
    out = {}
    for column, places in found.items():
        nearest = min(places, key=lambda p: abs(p[0] - anchor[0]))
        if alone or abs(nearest[0] - anchor[0]) <= NEAR:
            out[column] = finder.cell(anchor if column == first else nearest)
    return out
