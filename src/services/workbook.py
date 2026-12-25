"""A collection as an Excel file: the rows on one sheet, the proof of each value on another."""

from __future__ import annotations

import io
import re
from datetime import UTC, datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

_LONGEST = 32_000  # characters; Excel refuses a cell of more than 32,767
_NUMBER = re.compile(
    r"([^\w\s.,+\-\u2212]{0,3})\s?([-\u2212]?)(\d{1,3}(?:,\d{3})+|\d{1,15})(\.\d{1,6})?\s?(%?)"
)


def _numbers(values: list[str]) -> tuple[list[float | int | None], str] | None:
    """The column as numbers and how to show them, or None when one value is not surely one.

    One doubtful value keeps the whole column as text: a wrong number is worse than none.
    """
    found: list[float | int | None] = []
    signs: set[tuple[str, str]] = set()
    lengths: set[int] = set()
    places, grouped = 0, False
    for value in values:
        if not value.strip():
            found.append(None)
            continue
        match = _NUMBER.fullmatch(value.strip())
        if not match:
            return None
        sign, minus, whole, decimals, percent = match.groups(default="")
        # 007 is a code. 0,500 is a half, and 1.234 over a thousand, in half of the world.
        if re.match(r"0[\d,]", whole) or len(decimals) == 4 and "," not in whole:
            return None
        signs.add((sign, percent))
        lengths |= {len(decimals)} if decimals else set()
        places, grouped = max(places, len(decimals) - 1), grouped or "," in whole
        number = float(("-" if minus else "") + whole.replace(",", "") + decimals)
        number = number / 100 if percent else number
        found.append(number if decimals or percent else int(number))
    if len(signs) != 1:  # nothing in it, or prices in two currencies
        return None
    sign, percent = signs.pop()
    if set(sign) & set("<>~#≈≤≥≦≧"):  # below 5 is not 5
        return None
    if len(lengths) > 1 and not (sign or percent):  # 3.9 and 3.10 are versions
        return None
    shown = ("#,##0" if grouped else "0") + ("." + "0" * places if places else "") + percent
    if sign and not set(sign) & set('"\\'):
        shown = f'"{sign}"{shown}'
    return found, shown


def _write(cell: Cell, text: str) -> None:
    """Text stays text, also when a page wrote something that starts like a formula."""
    cell.value = ILLEGAL_CHARACTERS_RE.sub("", text)[:_LONGEST]
    cell.data_type = "s"


def _finish(sheet: Worksheet, titles: list[str], widths: list[int]) -> None:
    for i, (title, width) in enumerate(zip(titles, widths, strict=True), 1):
        cell = sheet.cell(1, i)
        _write(cell, title)
        cell.font = Font(name="Calibri", size=11, bold=True)
        cell.fill = PatternFill("solid", fgColor="E8EDF4")
        sheet.column_dimensions[get_column_letter(i)].width = width
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions


def build(names: list[str], rows: list[dict[str, Any]]) -> bytes:
    book = Workbook()
    table, proof = book.active, book.create_sheet("Sources")
    table.title = "Rows"
    cells = [[row["cells"].get(name) or {} for name in names] for row in rows]
    top = Alignment(vertical="top", wrap_text=True)

    widths = []
    for i in range(len(names)):
        values = [row[i].get("value", "") for row in cells]
        numbers = _numbers(values)
        for r, value in enumerate(values, 2):
            cell = table.cell(r, i + 1)
            if numbers:
                cell.value, cell.number_format = numbers[0][r - 2], numbers[1]
            elif value:
                _write(cell, value)
            cell.alignment = Alignment(vertical="top", wrap_text=not numbers)
        widths.append(min(60, max(12, len(names[i]) + 4, *(len(v) + 2 for v in values))))

    at = len(names) + 1
    line = 2
    for r, (row, found) in enumerate(zip(rows, cells, strict=True), 2):
        page = table.cell(r, at)
        _write(page, row["source_url"])
        page.alignment = Alignment(vertical="top")
        read = datetime.fromisoformat(row["fetched_at"]).astimezone(UTC).replace(tzinfo=None)
        when = table.cell(r, at + 1, read.replace(microsecond=0))
        when.number_format, when.alignment = "yyyy-mm-dd hh:mm", Alignment(vertical="top")
        for name, cell in zip(names, found, strict=True):
            if not cell:
                continue
            proof.cell(line, 1, r)
            # A value from the page behind the row stands on that page, not on the list.
            at_page = cell.get("source_url") or row["source_url"]
            for i, text in enumerate((name, cell["value"], cell["quote"], at_page), 2):
                _write(proof.cell(line, i), text)
                proof.cell(line, i).alignment = top
            line += 1

    _finish(table, [*names, "Page", "Read on (UTC)"], [*widths, 45, 18])
    _finish(
        proof,
        ["Row", "Column", "Value on the page", "The words around it", "Page"],
        [8, 20, 35, 80, 45],
    )
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
