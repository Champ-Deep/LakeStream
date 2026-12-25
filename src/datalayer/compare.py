"""What is new, changed or gone between two readings of the same pages. No I/O.

A false alarm costs more trust than a late one, so what cannot be told is not claimed:
a row counts as gone only when its site was read to the end, and a new row at the tail of a
list that was cut off last time was only out of reach before.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any
from urllib.parse import urlsplit

EVERYWHERE = "*"  # in ``open_ends``: the whole reading was cut off, not one site
BY_MODEL = "text"  # found_in of rows that a language model read, whose wording can vary
MANY = 5  # rows of one site; over half of them gone at once is more often a broken page

_NUMBER = re.compile(r"^\W{0,4}\d[\d.,\s]*(?:\W|\b)")


@dataclass
class Seen:
    """One row of one reading, in the order the pages show them."""

    cells: dict[str, Any]
    found_in: str
    source_url: str
    id: int | None = None  # of the known row
    missed: int = 0

    @property
    def site(self) -> str:
        return urlsplit(self.source_url).netloc

    def value(self, column: str) -> str:
        cell = self.cells.get(column)
        return " ".join(cell["value"].split()).casefold() if cell else ""


@dataclass
class Difference:
    added: list[Seen] = field(default_factory=list)
    quiet: list[Seen] = field(default_factory=list)  # new to us, but not new there
    changed: list[tuple[Seen, Seen, list[str]]] = field(default_factory=list)
    same: list[tuple[Seen, Seen]] = field(default_factory=list)
    gone: list[Seen] = field(default_factory=list)
    unconfirmed: list[Seen] = field(default_factory=list)  # may still be there


def key_columns(columns: list[str], rows: list[Seen]) -> list[str]:
    """The fewest columns that tell all rows apart, the earlier ones first.

    Columns that mostly hold numbers, such as a price, are left out: they are what changes.
    """
    def numbers(column: str) -> bool:
        values = [v for r in rows if (v := r.value(column))]
        return bool(values) and sum(bool(_NUMBER.match(v)) for v in values) * 2 > len(values)

    first, *steady = [c for c in columns if not numbers(c)] or columns[:1]
    best = [first]
    most = 0
    for size in range(3):
        for more in combinations(steady, size):
            names = [first, *more]
            different = len({tuple(r.value(c) for c in names) for r in rows})
            if different > most:
                best, most = names, different
            if different == len(rows):
                return names
    return best


def _differing(before: Seen, after: Seen, columns: list[str]) -> list[str]:
    """Columns with another value. One that was not found this time keeps its last value."""
    changed = []
    for column in columns:
        old, new = before.value(column), after.value(column)
        if not new or old == new:
            continue
        # A value from the page behind a row can also be the model's, which its cell does not say.
        wording = BY_MODEL in (before.found_in, after.found_in) or "source_url" in (
            after.cells[column] or {})
        if old and wording and _within(old, new):
            continue
        changed.append(column)
    return changed


def _within(a: str, b: str) -> bool:
    """The same words, with more or fewer around them: "$5" and "$5 per month"."""
    short, long = sorted((a, b), key=len)
    return re.search(rf"(?<!\w){re.escape(short)}(?!\w|[.,]\d)", long) is not None


def compare(
    columns: list[str], keys: list[str], known: list[Seen], now: list[Seen],
    open_before: set[str], open_now: set[str],
) -> Difference:
    """``open_before`` and ``open_now`` name the sites that were not read to the end."""
    result = Difference()
    groups: dict[tuple[str, ...], list[Seen]] = defaultdict(list)
    for row in known:
        groups[tuple(row.value(c) for c in keys)].append(row)

    new: list[tuple[int, Seen]] = []
    found: set[int] = set()  # places in ``now`` that hold a known row
    waiting: dict[tuple[str, ...], list[tuple[int, Seen]]] = defaultdict(list)
    for place, row in enumerate(now):
        group = groups[tuple(row.value(c) for c in keys)]
        for old in group:
            if not _differing(old, row, columns):
                group.remove(old)
                result.same.append((old, row))
                found.add(place)
                break
        else:
            waiting[tuple(row.value(c) for c in keys)].append((place, row))
    for key, rows in waiting.items():
        group = groups[key]
        if len(rows) == len(group) == 1:
            [(place, row)], [old] = rows, group
            result.changed.append((old, row, _differing(old, row, columns)))
            group.clear()
            found.add(place)
        else:  # several with one name: which became which cannot be told
            new += rows

    last: dict[str, int] = {}
    for place in found:
        last[now[place].site] = max(place, last.get(now[place].site, -1))
    for place, row in sorted(new, key=lambda n: n[0]):
        cut_off = EVERYWHERE in open_before or row.site in open_before
        behind = place > last.get(row.site, -1)
        (result.quiet if cut_off and behind else result.added).append(row)

    missing = [r for group in groups.values() for r in group]
    known_on, missing_on = (Counter(r.site for r in rows) for rows in (known, missing))
    for row in missing:
        many = missing_on[row.site] >= MANY and missing_on[row.site] * 2 > known_on[row.site]
        if EVERYWHERE in open_now or row.site in open_now:
            result.unconfirmed.append(row)
        elif (row.found_in == BY_MODEL or many) and not row.missed:
            # The model may have passed over it, or the page came half empty: believed the
            # second time.
            row.missed = 1
            result.unconfirmed.append(row)
        else:
            result.gone.append(row)
    return result
