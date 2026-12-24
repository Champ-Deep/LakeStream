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
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from selectolax.parser import HTMLParser, Node

MAX_KEYS = 30
MAX_GROUPS = 6
MIN_MAIN_TEXT = 200
MAX_VALUE = 1_000
MAX_QUOTE = 400
MAX_BLOCKS = 1_000
MAX_WIDTH = 60  # columns of a table
_NOISE = "script, style, noscript, template, svg, iframe, nav, footer, dialog, form select"
# Attributes that say something a reader of the page can also see or follow.
_ATTRIBUTES = {"a": ("href", "title"), "img": ("alt",), "time": ("datetime",),
               "data": ("value",), "meter": ("value",), "abbr": ("title",)}
_PIECES = {"span", "sup", "sub", "b", "strong", "small", "em", "i"}
_BARE_NUMBER = re.compile(r"\d[\d.,]*\s?[kKmMbB]?\+?")
_LABEL = re.compile(r"[^\W\d_][^\W\d_ ]*(?: [^\W\d_]+)?")
BESIDE = "number beside > "  # a path and no name, since "2 locations" is not where they are
ABOVE = "heading above the table"
_LISTED = re.compile(
    r"\s+(\d{4}-\d\d-\d\d \d\d:\d\d|\d\d-\w{3}-\d{4} \d\d:\d\d)\s+(-|[\d.]+[KMGT]?)")
_HEADING = re.compile(r"(?:^|> )h[1-6]\b")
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
    names: tuple[str, ...] = ()  # the columns of a table, also those without a value

    @property
    def blank(self) -> list[str]:
        """Columns with a value in few rows or none.

        One heading can stand over two columns, a logo and the name. Then the second has the
        values, and the column is not blank.
        """
        keys = self.keys
        return [n for n in self.names
                if n not in keys and not any(k.startswith(f"{n} #") for k in keys)]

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


def _in_pieces(node: Node) -> str:
    """The text of an amount that is written in several pieces, such as "$" and "25"."""
    parts = _children(node)
    if len(parts) < 2 or _own_text(node) or not all(
            c.tag in _PIECES and _own_text(c) and not _children(c) for c in parts):
        return ""
    numbers = [c for c in parts if re.search(r"\d", _all_text(c))]
    if len(numbers) > 1 and not (  # 4.1 and 121 are a rating and its reviews, but 9 and 99 cents
            len(numbers) == 2 and (numbers[1].tag == "sup" or _all_text(numbers[1])[0] in ".,")):
        return ""
    whole = _all_text(node)
    return whole if re.fullmatch(r"\D{0,4}\d[\d.,\s]*\D{0,4}", whole) else ""


def _labelled(node: Node) -> tuple[str, str] | None:
    """What a bare number and the word beside it say, such as "6.12k" above "likes"."""
    parts = [_all_text(c) for c in _children(node)]
    if len(parts) != 2 or _own_text(node):
        return None
    for label, number in (parts, parts[::-1]):
        if _BARE_NUMBER.fullmatch(number) and _LABEL.fullmatch(label):
            return label, number
    return None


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
        if pair := _labelled(node):
            put(BESIDE + pair[0], pair[1])
        if own := _own_text(node):
            whole = _all_text(node)
            put(name, whole if len(whole) <= MAX_VALUE else own)
        if amount := _in_pieces(node):
            put(name, amount)
        for attribute, (value, said) in _attributes(node, base).items():
            put(f"{name} @{attribute}", value, said)
        if amount:
            return
        if depth < 12:
            for child in _children(node):
                if child.tag == "thead":
                    continue  # the names of a table's columns are not values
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
    def names(group: Group) -> set[str]:
        return {c.value for row in group.rows for k, c in row.items() if _HEADING.search(k)}

    named = [(g, names(g), sum(" #" in k for k in g.keys) * 3 > len(g.keys)) for g in groups]

    def rank(entry: tuple[Group, set[str], bool]) -> int:
        """Blocks with a heading of their own come first: a card, and not a piece of one.

        A block that says the same things again and again is a section around the real blocks,
        when these have names too. Otherwise it is a card with, say, a price per currency.
        """
        _, own, repeats = entry
        if repeats and (not own or any(n and n <= own for _, n, again in named if not again)):
            return 2
        return 0 if own else 1

    return [g for g, _, _ in sorted(named, key=rank)]


def _span(cell: Node, name: str) -> int:
    value = cell.attributes.get(name) or "1"
    return min(max(int(value), 1), MAX_WIDTH) if value.isdecimal() and len(value) < 6 else 1


def _grid(table: Node) -> list[list[Node]]:
    """The table as a person sees it: a cell over two columns or rows stands in both."""
    rows: list[list[Node]] = []
    hanging: dict[int, tuple[int, Node]] = {}  # column: (rows still to fill, the cell above)
    for tr in table.css("tr")[:MAX_BLOCKS]:
        cells = [c for c in _children(tr) if c.tag in ("td", "th")]
        if not cells:
            continue
        row: list[Node] = []
        while (cells or len(row) in hanging) and len(row) < MAX_WIDTH:
            at = len(row)
            if at in hanging:
                left, cell = hanging.pop(at)
                if left > 1:
                    hanging[at] = (left - 1, cell)
                row.append(cell)
                continue
            cell = cells.pop(0)
            for _ in range(_span(cell, "colspan")):
                if len(row) in hanging:
                    break
                if (down := _span(cell, "rowspan")) > 1:
                    hanging[len(row)] = (down - 1, cell)
                row.append(cell)
        rows.append(row)
    return rows


def _column_names(tops: list[list[Node]]) -> list[str]:
    """A name for each column. Two rows of headings make one name: "Price Monthly"."""
    names: list[str] = []
    for i in range(max(len(r) for r in tops)):
        parts = dict.fromkeys(_all_text(r[i]) for r in tops if i < len(r))
        name = base = _cut(" ".join(p for p in parts if p), 80) or f"column {i + 1}"
        n = 1
        while name in names:
            n += 1
            name = f"{base} #{n}"
        names.append(name)
    return names


_OTHERS = re.compile(
    r"\b(related|similar|recommend\w*|also (?:like|bought|viewed)|compare)\b", re.IGNORECASE)


def _beside_the_point(node: Node) -> bool:
    """Whether a table of facts stands under a heading such as "Related products"."""
    at: Node | None = node
    for _ in range(4):
        if at is None or at.tag in ("body", "html"):
            return False
        marks = f"{at.attributes.get('class') or ''} {at.attributes.get('id') or ''}"
        before = at.prev
        while before is not None and before.tag.startswith("-"):
            before = before.prev
        if before is not None and re.fullmatch(r"h[1-6]", before.tag):
            marks += " " + _all_text(before)
        if _OTHERS.search(re.sub(r"[-_]", " ", marks)):
            return True
        at = at.parent
    return False


def _heading_above(node: Node) -> str:
    """The nearest heading in front of a table, also when both stand in boxes of their own."""
    at: Node | None = node
    for _ in range(4):
        if at is None or at.tag in ("body", "html"):
            break
        before = at.prev
        while before is not None:
            if re.fullmatch(r"h[1-6]", before.tag):
                return _all_text(before)
            if not before.tag.startswith("-") and (inside := before.css("h1,h2,h3,h4,h5,h6")):
                return _all_text(inside[-1])
            before = before.prev
        at = at.parent
    return ""


def _joined(tables: list[tuple[Node, Group]]) -> list[Group]:
    """Tables with the same columns as one, such as a price list with a table for each service.

    Each row then says which heading it stood under. A table that has another value for the
    same name stays apart, such as the yearly prices below the monthly ones.
    """
    alike: list[tuple[tuple[str, ...], dict[str, set[str]], list[tuple[Node, Group]]]] = []
    for node, group in tables:
        first = group.names[0]
        said = {r[first].value: {f"{k}\n{c.value}" for k, c in r.items()}
                for r in group.rows if first in r}
        for names, known, same in alike:
            if names == group.names and all(v == known.get(n, v) for n, v in said.items()):
                known.update(said)
                same.append((node, group))
                break
        else:
            alike.append((group.names, said, [(node, group)]))
    groups = []
    for _, _, same in alike:
        whole = same[0][1]
        if len(same) > 1:
            whole = Group("table", names=whole.names)
            for node, group in same:
                above = _cut(_heading_above(node), 80)
                for row in group.rows[:MAX_BLOCKS - len(whole.rows)]:
                    whole.rows.append(row | ({ABOVE: Cell(above, above)} if above else {}))
        groups.append(whole)
    return groups


def _listings(tree: HTMLParser, base: str) -> list[Group]:
    """A web server's own list of a folder: a link, a date and a size on each line."""
    groups = []
    for block in tree.css("pre"):
        if block.css_first("pre pre"):
            continue
        rows = []
        for link in block.css("a[href]")[:MAX_BLOCKS]:
            after = link.next
            said = _LISTED.match(after.text() or "") if after and after.tag == "-text" else None
            address = _attributes(link, base).get("href")
            if not said or not address:
                continue
            name, (date, size) = _all_text(link), said.groups()
            if name.endswith("..>"):  # cut to the width of the screen
                name = unquote(urlsplit(address[0]).path.rstrip("/").rsplit("/", 1)[-1])
            quote = _cut(f"{name} {date} {size}", MAX_QUOTE)
            rows.append({"Name": Cell(name, quote), "Name @href": Cell(*address),
                         "Last modified": Cell(date, quote)}
                        | ({"Size": Cell(size, quote)} if size != "-" else {}))
        if len(rows) >= 3:
            groups.append(Group("table", rows))
    return groups


def _tables(tree: HTMLParser, base: str) -> list[Group]:
    groups = []
    tables: list[tuple[Node, Group]] = []
    for table in tree.css("table"):
        if table.css_first("table table"):
            continue  # a table that only lays out the page
        rows = _grid(table)
        if len(rows) < 2:
            continue
        if all(len(r) == 2 and r[0].tag == "th" and r[1].tag == "td" for r in rows):
            if not _beside_the_point(table):
                groups.append(_facts([(r[0], r[1]) for r in rows], base))
            continue
        tops = 0
        while tops < min(3, len(rows) - 1) and all(c.tag == "th" for c in rows[tops]) and not (
                # Below the names, one cell over the whole width is a heading between the rows.
                tops and len({c.mem_id for c in rows[tops]}) == 1
                and len({c.mem_id for c in rows[tops - 1]}) > 1):
            tops += 1
        tops = tops or int(table.css_first("thead") is not None)
        if not tops or len(rows[0]) < 2:
            continue
        names = _column_names(rows[:tops])
        group = Group("table", names=tuple(names))
        for cells in rows[tops:MAX_BLOCKS]:
            if len(cells) > 1 and len({c.mem_id for c in cells}) == 1:
                continue  # one cell over the whole width is a heading between the rows
            each = {c.mem_id: _all_text(c) for c in cells}
            quote = _cut(" | ".join(each.values()), MAX_QUOTE)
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
            tables.append((table, group))
    return groups + _joined(tables) + _listings(tree, base)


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
        if len(pairs) >= 2 and not _beside_the_point(dl):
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
        value = squeeze(re.sub(r"<[^<>]+>", " ", str(thing)[:MAX_VALUE * 4]))
        if path.rsplit(".", 1)[-1] in ("url", "sameAs") and (url := _link(value, base)):
            value = url
        if value:
            value = _cut(value, MAX_VALUE)
            out[path] = Cell(value, _cut(f"{path}: {value}", MAX_QUOTE))
    return out


def _page_data(tree: HTMLParser, base: str) -> list[tuple[str, Group]]:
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
            # Numbers stay as they are written: 49.90 is not 49.9.
            visit(json.loads(script.text(deep=True), strict=False, parse_float=str, parse_int=str))
        except (ValueError, RecursionError):
            continue
    return [(name, Group("page_data", rows)) for name, rows in by_type.items()]


# --- a whole page -------------------------------------------------------------------


@dataclass
class Page:
    groups: list[Group]
    # What the page says about its own subject, as groups of one row, the surest first.
    one: list[Group]
    next_url: str | None
    # How many rows the tables have, for each set of columns. Not all of them are in groups.
    sizes: Counter[tuple[str, ...]] = field(default_factory=Counter)
    # Addresses that the site asks programs not to follow.
    not_to_follow: set[str] = field(default_factory=set)


def _filters(tree: HTMLParser) -> list[Node]:
    """The labels of checkboxes beside a list. They are no entries.

    A plan or an extra that a person ticks is one, and so is a question that folds out.
    """
    found = []
    for box in tree.css('input[type="checkbox"]'):
        label = box.parent
        while label is not None and label.tag not in ("label", "body"):
            label = label.parent
        if label is None or label.tag == "body":
            label = tree.css_first(f'label[for="{id}"]') if re.fullmatch(
                r"[\w-]+", id := box.attributes.get("id") or "") else None
        if label is None:
            continue
        after = label.next
        while after is not None and after.tag.startswith("-"):
            after = after.next
        folds = after is not None and after.tag not in ("input", "label") and len(
            _all_text(after)) > 20
        said = _all_text(label)
        if not (folds or len(said) > 60 or label.css_first("h1,h2,h3,h4,h5,h6,p")
                or re.search(r"[$€£¥₹]", said)):
            found.append(label)
    return found


def _asks_consent(node: Node | None) -> bool:
    """Whether it stands in a cookie notice, which on a short page is the longest text."""
    while node is not None and node.tag != "body":
        if re.search("cookie|consent", f"{node.attributes.get('id')} "
                     f"{node.attributes.get('class')}", re.IGNORECASE):
            return True
        node = node.parent
    return False


def _main_text(tree: HTMLParser) -> str:
    """The longest run of paragraphs in one place, such as a biography or a description."""
    runs: dict[int, list[str]] = {}
    for p in tree.css("p"):
        if p.parent is not None and not _asks_consent(p) and (text := _all_text(p)):
            runs.setdefault(p.parent.mem_id, []).append(text)
    text = max((" ".join(run) for run in runs.values()), key=len, default="")
    return text if len(text) >= MIN_MAIN_TEXT else ""


def read(html: str, url: str) -> Page:
    """Everything on a page that already looks like data."""
    tree = HTMLParser(html)
    base_tag = tree.css_first("base[href]")
    base = (_link(base_tag.attributes.get("href") or "", url) if base_tag else None) or url
    next_url = _next_link(tree, base, url)
    not_to_follow = {to for a in tree.css('a[rel~="nofollow"]')
                     if (to := _link(a.attributes.get("href") or "", base))}
    data = _page_data(tree, base)
    about_it: dict[str, Cell] = {}
    for tag, name in (("title", "page title"), ("h1", "main heading")):
        node = tree.css_first(tag)
        if node and (text := _all_text(node)):
            about_it[name] = Cell(_cut(text, MAX_VALUE), _cut(text, MAX_QUOTE))
    about = tree.css_first('meta[name="description"]')
    if about and (text := squeeze(about.attributes.get("content"))):
        about_it["page description"] = Cell(_cut(text, MAX_VALUE), _cut(text, MAX_QUOTE))

    for noise in tree.css(_NOISE):
        noise.decompose()
    for label in _filters(tree):
        label.decompose()
    subject = about_it.get("main heading") or about_it.get("page title")
    for key, cell in _subject_data(data, subject, urlsplit(url).path).items():
        about_it.setdefault(key, cell)
    # A long text is better pointed at than copied word by word, which takes a model minutes.
    if text := _main_text(tree):
        about_it.setdefault("main text", Cell(_cut(text, MAX_VALUE), _cut(text, MAX_QUOTE)))
    tables = _tables(tree, base)
    facts = _merged(
        [g for g in tables if g.kind == "facts"] + _definition_lists(tree, base), subject)
    tables = [g for g in tables if g.kind == "table"]
    sizes: Counter[tuple[str, ...]] = Counter()
    for group in tables:
        sizes[group.names] += len(group.rows)
    # The first table and the largest others, in the order of the page.
    kept = {id(g) for g in tables[:1] + sorted(tables[1:], key=lambda g: -len(g.rows))[:2]}
    tables = [g for g in tables if id(g) in kept]
    many = [g for _, g in data if len(g.rows) > 1]
    groups = (many[:2] + tables + _lists(tree, base))[:MAX_GROUPS]
    return Page(groups, [Group("facts", [row]) for row in (about_it, facts) if row], next_url,
                sizes, not_to_follow)


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def same_thing(name: Cell | None, subject: Cell | None) -> bool:
    """Whether a name is that of the page's subject, give or take a few words."""
    if name is None or subject is None:
        return True
    a, b = _tokens(name.value), _tokens(subject.value)
    return bool(a and b) and len(a & b) >= 0.6 * min(len(a), len(b))


# These describe who runs the site, or the page itself, on every page of it.
_OF_THE_SITE = {"Organization", "Corporation", "LocalBusiness", "Person", "WebPage", "OnlineStore",
                "CollectionPage", "ItemPage", "AboutPage", "ContactPage", "FAQPage", "Question"}


def _subject_data(data: list[tuple[str, Group]], subject: Cell | None,
                  path: str) -> dict[str, Cell]:
    """The one thing in the page's data that the page is about, or nothing."""
    of_the_site = []
    for kind, group in data:
        for row in group.rows:
            name = row.get("name") or row.get("headline") or row.get("title")
            if kind in _OF_THE_SITE:
                if path in ("", "/") or name and same_thing(name, subject):
                    of_the_site.append(row)
            elif same_thing(name, subject) and (name or len(group.rows) == 1):
                return row
    return of_the_site[0] if of_the_site else {}


_NAMES = {"name", "title", "product", "product name", "company", "company name"}


def _merged(groups: list[Group], subject: Cell | None) -> dict[str, Cell]:
    """Tables of facts as one row. What two of them say differently is left out."""
    out: dict[str, Cell] = {}
    doubted = set()
    for row in (g.rows[0] for g in groups if g.rows):
        if any(k.lower() in _NAMES and not same_thing(c, subject) for k, c in row.items()):
            continue
        for key, cell in row.items():
            if out.setdefault(key, cell).value != cell.value:
                doubted.add(key)
    return {k: c for k, c in out.items() if k not in doubted}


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


# A link's address, which may have one pair of brackets in it. Neither pattern can start
# again inside itself, or a page full of brackets would take minutes.
_TARGET = r"\([^()]*(?:\([^()]*\)[^()]*)*\)"


def plain(text: str) -> str:
    """Text for reading and matching: no Markdown marks, images or link targets."""
    text = re.sub(r"!\[[^\[\]]*\]" + _TARGET, " ", text)
    text = re.sub(r"\[([^\[\]]*)\]" + _TARGET, r"\1", text)
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|~>])", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}(#{1,6}|>|[-*+])\s+", "", text)
    text = re.sub(r"(\*\*|__|`)", "", text)
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFC", text).translate(_SAME))


class Finder:
    """Finds a value in a page's text, whatever its spacing and capitals."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._known: dict[str, list[tuple[int, int]]] = {}

    def places(self, value: str) -> list[tuple[int, int]]:
        """Where the value stands, in the order of the page."""
        if value not in self._known:
            self._known[value] = self._look_for(value)
        return self._known[value]

    def _look_for(self, value: str) -> list[tuple[int, int]]:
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
MAX_ANCHORS = 200  # places of a row's first value that are looked at


def _nearest(places: list[tuple[int, int]], start: int) -> tuple[int, int]:
    at = bisect_left(places, (start, 0))
    return min(places[max(at - 1, 0):at + 1], key=lambda p: abs(p[0] - start))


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
        return sum(min(abs(_nearest(places, anchor[0])[0] - anchor[0]), NEAR) for places in others)

    anchor = min(found[first][:MAX_ANCHORS], key=distance)
    out = {}
    for column, places in found.items():
        nearest = _nearest(places, anchor[0])
        if alone or abs(nearest[0] - anchor[0]) <= NEAR:
            out[column] = finder.cell(anchor if column == first else nearest)
    return out
