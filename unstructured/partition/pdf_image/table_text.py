"""Puts the text of a table in the row order of its inferred cells without changing its words."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from itertools import takewhile

from lxml.etree import ParserError

from unstructured.common.html_table import HtmlTable


def table_text_in_row_order(text: str, text_as_html: str) -> str:
    """Return the words of `text` in the order of the cells in `text_as_html`, when that is safe.

    The text of a table region follows the order of the text blocks inside it, which for many
    tables runs column by column. The cells are in row order (rows top to bottom, cells left to
    right) but their characters can come from a separate OCR pass over the table image, so they
    only decide the order. The result always holds exactly the whitespace-separated words of
    `text`, joined by single spaces, or with one line per row when `text` has line breaks.

    `text` is returned unchanged unless each of its words occurs exactly as often in the cells,
    ignoring case and punctuation. When several words of `text` differ only in those, like "40" and
    "-40", the cells must spell all of them the same way because otherwise there is no telling
    which one belongs where. `text` is also kept when the new order would separate a standalone
    mark from its number, like "- 40". Cell words that `text` does not have are left out.
    """
    try:
        table = HtmlTable.from_html_text(text_as_html)
    except (ParserError, ValueError):
        return text

    cell_rows = [" ".join(row.iter_cell_texts()).split() for row in table.iter_rows()]
    words = text.split()
    spellings = _spellings_by_key(words)
    cell_spellings = _spellings_by_key([word for row in cell_rows for word in row])
    for key, counts in spellings.items():
        cell_counts = cell_spellings.get(key, Counter())
        if sum(counts.values()) != sum(cell_counts.values()):
            return text
        if len(counts) > 1 and counts != cell_counts:
            return text

    rows: list[list[str]] = []
    for cell_row in cell_rows:
        row: list[str] = []
        for cell_word in cell_row:
            counts = spellings.get(_key(cell_word))
            if counts:
                row.append(next(iter(counts)) if len(counts) == 1 else cell_word)
        if row:
            rows.append(row)

    row_words = [word for row in rows for word in row]
    if row_words == words or _marks_beside_numbers(row_words) != _marks_beside_numbers(words):
        return text
    return ("\n" if "\n" in text.strip() else " ").join(" ".join(row) for row in rows)


def _key(word: str) -> str:
    """What `word` is matched by: its letters and digits, or all of it when it has neither."""
    return re.sub(r"[\W_]+", "", word).casefold() or word


def _spellings_by_key(words: list[str]) -> dict[str, Counter[str]]:
    """Count the different spellings of each key, like `{"40": Counter({"40": 1, "-40": 1})}`."""
    spellings: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for word in words:
        spellings[_key(word)][word] += 1
    return dict(spellings)


def _marks_beside_numbers(words: list[str]) -> Counter[tuple[str, ...]]:
    """Count each run of standalone marks together with the number it belongs to.

    "( 40 ) - 35" gives `("(", "40")`, `("40", ")")` and `("-", "35")`. Closing marks belong to
    the number before them and other marks to the number after them or, without one, to the number
    before them.
    """

    def is_number(word: str) -> bool:
        return any(c.isdigit() for c in word)

    marks: Counter[tuple[str, ...]] = Counter()
    run: list[str] = []
    before = ""
    for word in [*words, "end"]:
        if not any(c.isalnum() for c in word):
            run.append(word)
            continue
        closing = list(takewhile(lambda mark: not mark.strip(")]}%"), run))
        opening = run[len(closing) :]
        if closing and is_number(before):
            marks[(before, *closing)] += 1
        if opening and is_number(word):
            marks[(*opening, word)] += 1
        elif opening and is_number(before):
            marks[(before, *opening)] += 1
        run = []
        before = word
    return marks
