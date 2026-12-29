"""Put right-to-left text (Arabic, Hebrew, Persian, ...) of a PDF in reading order.

A PDF stores where each glyph is drawn, not the order in which it is read. pdfminer keeps the order
of the content stream, which for right-to-left text is usually the visual, left-to-right one, so
words come out backwards. It also ends a line where the stream jumps back, such as at a number
inside an Arabic sentence. Here the parts of such a line are joined again and its characters are
put in reading order, which is the reverse of what the Unicode Bidirectional Algorithm does to
display them.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Iterator, Optional, Union

from pdfminer.layout import (
    LAParams,
    LTAnno,
    LTChar,
    LTComponent,
    LTContainer,
    LTExpandableContainer,
    LTFigure,
    LTLayoutContainer,
    LTPage,
    LTTextLine,
    LTTextLineHorizontal,
)

# -- Hebrew, Arabic, Syriac, Thaana, NKo and related blocks, including presentation forms --
_RE_RTL = re.compile(
    "[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc\U00010800-\U00010fff\U0001e800-\U0001efff]"
)
_RE_PRESENTATION_FORM = re.compile("[\ufb1d-\ufdff\ufe70-\ufefc]")

_CLOSING_BRACKETS = {"(": ")", "[": "]", "{": "}", "«": "»"}
_MIRRORED_BRACKETS = {**_CLOSING_BRACKETS, **{c: o for o, c in _CLOSING_BRACKETS.items()}}

# -- One base character followed by the marks drawn on it. A `None` character is a gap between
# -- words that has no space glyph.
_Cluster = list[Optional[LTChar]]


class _ReadingOrderLines(LTLayoutContainer):
    """Groups characters into lines like pdfminer, with right-to-left text in reading order."""

    def group_objects(
        self, laparams: LAParams, objs: Iterable[LTComponent]
    ) -> Iterator[LTTextLine]:
        objs = list(objs)
        lines = super().group_objects(laparams, objs)
        text = "".join(obj.get_text() for obj in objs if isinstance(obj, LTChar))
        if not _RE_RTL.search(text):
            return lines
        return _lines_in_reading_order(lines, laparams, mostly_rtl=_is_mostly_rtl(text))


class ReadingOrderPage(_ReadingOrderLines, LTPage):
    """An `LTPage` whose right-to-left text is in reading order."""


class ReadingOrderFigure(_ReadingOrderLines, LTFigure):
    """An `LTFigure` whose right-to-left text is in reading order."""


def _lines_in_reading_order(
    lines: Iterable[LTTextLine], laparams: LAParams, mostly_rtl: bool
) -> Iterator[LTTextLine]:
    """Generate `lines`, joining and reordering those that hold right-to-left text."""
    row: list[LTTextLine] = []
    for line in lines:
        if row and not _is_on_row(line, row, laparams):
            yield from _read_row(row, laparams, mostly_rtl)
            row = []
        row.append(line)
    yield from _read_row(row, laparams, mostly_rtl)


def _is_on_row(line: LTTextLine, row: list[LTTextLine], laparams: LAParams) -> bool:
    last = row[-1]
    return (
        _is_upright(last)
        and _is_upright(line)
        and last.is_voverlap(line)
        and last.voverlap(line) > laparams.line_overlap * min(last.height, line.height)
    )


def _read_row(row: list[LTTextLine], laparams: LAParams, mostly_rtl: bool) -> Iterator[LTTextLine]:
    """Generate the lines of one row, joining the parts that no wide gap separates."""
    if not any(_RE_RTL.search(line.get_text()) for line in row) or not _is_upright(row[0]):
        yield from row
        return

    # -- the parts can be stored in any order, so neighbors are found by position --
    groups: list[list[LTTextLine]] = []
    right_edge = 0.0
    for line in sorted(row, key=lambda line: line.x0):
        if groups and line.x0 - right_edge < laparams.char_margin * max(
            _max_char_width(groups[-1][-1]), _max_char_width(line)
        ):
            groups[-1].append(line)
            right_edge = max(right_edge, line.x1)
        else:
            groups.append([line])
            right_edge = line.x1
    for parts in groups:
        if any(_RE_RTL.search(part.get_text()) for part in parts):
            yield _join_line(parts, laparams, mostly_rtl)
        else:
            yield from parts


def _max_char_width(line: LTTextLine) -> float:
    return max(char.width for char in line if isinstance(char, LTChar))


def _is_upright(line: LTTextLine) -> bool:
    """Whether `line` is horizontal and its glyphs are neither rotated nor mirrored."""
    return isinstance(line, LTTextLineHorizontal) and all(
        char.upright and char.matrix[0] > 0 for char in line if isinstance(char, LTChar)
    )


def _join_line(parts: list[LTTextLine], laparams: LAParams, mostly_rtl: bool) -> LTTextLine:
    """The line that `parts` make up, with its characters in reading order."""
    chars = [char for part in parts for char in part if isinstance(char, LTChar)]
    clusters = _without_covered_spaces(_clusters_left_to_right(chars))
    clusters = _with_word_gaps(clusters, laparams.word_margin)

    line = LTTextLineHorizontal(laparams.word_margin)
    for cluster in _reading_order(clusters, mostly_rtl):
        for char in cluster:
            if char is None:
                LTContainer.add(line, LTAnno(" "))
                continue
            text = char.get_text()
            if _RE_PRESENTATION_FORM.search(text):
                # -- the shape of a letter at one place in a word, not the letter itself --
                char._text = unicodedata.normalize("NFKC", text).strip() or text
            # -- not `line.add()`, which adds a space wherever the text moves right --
            LTExpandableContainer.add(line, char)
    return line


def _clusters_left_to_right(chars: list[LTChar]) -> list[_Cluster]:
    """Group each mark in `chars` with its base character and sort the groups by position."""
    bases = [i for i, char in enumerate(chars) if not _is_mark(char)]
    if not bases:
        return [[char] for char in chars]

    before: dict[int, list[LTChar]] = {i: [] for i in bases}
    after: dict[int, list[LTChar]] = {i: [] for i in bases}
    next_base = 0
    for i, char in enumerate(chars):
        if next_base < len(bases) and bases[next_base] == i:
            next_base += 1
            continue
        # -- a mark is drawn on the base character just before or just after it in the stream --
        neighbors = bases[max(next_base - 1, 0) : next_base + 1]
        base = min(neighbors, key=lambda n: abs(_center(chars[n]) - _center(char)))
        (after if base < i else before)[base].append(char)

    clusters: list[_Cluster] = [[chars[i], *after[i], *reversed(before[i])] for i in bases]
    return sorted(clusters, key=lambda cluster: _center(cluster[0]))


def _without_covered_spaces(clusters: list[_Cluster]) -> list[_Cluster]:
    """Drop the spaces drawn on top of another character, which separate nothing on the page.

    Word writes one over the full stop that ends an Arabic sentence.
    """

    def is_covered(i: int) -> bool:
        space = clusters[i][0]
        return space.get_text().isspace() and any(
            not other[0].get_text().isspace() and space.hoverlap(other[0]) > space.width / 2
            for other in (*clusters[max(i - 1, 0) : i], *clusters[i + 1 : i + 2])
            if space.is_hoverlap(other[0])
        )

    return [cluster for i, cluster in enumerate(clusters) if not is_covered(i)]


def _with_word_gaps(clusters: list[_Cluster], word_margin: float) -> list[_Cluster]:
    """Add a `None` cluster wherever a gap separates two words, as pdfminer does."""
    result: list[_Cluster] = []
    right_edge: Optional[float] = None
    for cluster in clusters:
        char = cluster[0]
        margin = word_margin * max(char.width, char.height)
        if word_margin and right_edge is not None and right_edge < char.x0 - margin:
            result.append([None])
        result.append(cluster)
        right_edge = char.x1
    return result


def _reading_order(clusters: list[_Cluster], mostly_rtl: bool) -> list[_Cluster]:
    """Reorder `clusters`, which run from left to right on the page, as they are read."""
    kinds = _kinds(clusters)
    strong = [i for i, kind in enumerate(kinds) if kind in "LR"]
    # -- Text with right-to-left letters at both ends is right-to-left. Otherwise the line could
    # -- have either direction, and the rest of the page decides, unless the line ends on the right
    # -- like a left-to-right sentence.
    ends = {kinds[i] for i in (*strong[:1], *strong[-1:])}
    texts = [cluster[0].get_text() for cluster in clusters if cluster[0] is not None]
    last_char = "".join(texts).rstrip()[-1:]
    is_rtl = ends == {"R"} or (mostly_rtl and last_char not in tuple(".,:;!?"))
    if is_rtl:
        return _reversed_rtl(clusters, kinds)

    # -- in a left-to-right line, only the right-to-left phrases are reversed --
    result: list[_Cluster] = []
    i = 0
    while i < len(clusters):
        end = i + 1
        if kinds[i] == "R":
            for j in range(i + 1, len(clusters)):
                if kinds[j] == "L":
                    break
                if kinds[j] == "R":
                    end = j + 1
            result.extend(_reversed_rtl(clusters[i:end], kinds[i:end]))
        else:
            result.append(clusters[i])
        i = end
    return result


def _reversed_rtl(clusters: list[_Cluster], kinds: str) -> list[_Cluster]:
    """Reverse `clusters` but keep the numbers and left-to-right phrases inside them as they are."""
    result: list[_Cluster] = []
    brackets: list[LTChar] = []
    end = len(clusters)
    while end > 0:
        start = end - 1
        if kinds[start] in "LN":
            # -- a phrase goes on over spaces and punctuation, a number alone does not --
            has_letter = kinds[start] == "L"
            for j in range(start - 1, -1, -1):
                if kinds[j] == "R":
                    break
                if kinds[j] == "L":
                    has_letter = True
                if kinds[j] == "L" or (kinds[j] == "N" and (has_letter or j == start - 1)):
                    start = j
        char = clusters[start][0]
        if end - start == 1 and char is not None and char.get_text() in _MIRRORED_BRACKETS:
            brackets.append(char)
        result.extend(clusters[start:end])
        end = start
    _fix_mirrored_brackets(brackets)
    return result


def _fix_mirrored_brackets(brackets: list[LTChar]) -> None:
    """Swap the brackets of right-to-left text when that is what makes them pair up.

    An opening bracket is drawn as ")" there. Some PDFs, such as those Chrome writes, give the
    character that was drawn, and others, such as those Word writes, the one that was typed.
    """
    texts = [char.get_text() for char in brackets]
    mirrored = [_MIRRORED_BRACKETS[text] for text in texts]
    if _count_pairs(mirrored) > _count_pairs(texts):
        for char, text in zip(brackets, mirrored):
            char._text = text


def _count_pairs(brackets: list[str]) -> int:
    count = 0
    expected: list[str] = []
    for bracket in brackets:
        if bracket in _CLOSING_BRACKETS:
            expected.append(_CLOSING_BRACKETS[bracket])
        elif expected and expected[-1] == bracket:
            expected.pop()
            count += 1
    return count


def _kinds(clusters: list[_Cluster]) -> str:
    """One letter for each cluster: "L"eft-to-right, "R"ight-to-left, "N"umber or " " for others."""
    texts = [" " if cluster[0] is None else cluster[0].get_text() for cluster in clusters]
    classes = [unicodedata.bidirectional(text[0]) if text else "ON" for text in texts]
    kinds = ["L" if c == "L" else "R" if c in ("R", "AL") else " " for c in classes]
    for i, c in enumerate(classes):
        if c in ("EN", "AN"):
            kinds[i] = "N"
    for i in range(1, len(classes) - 1):
        # -- the "." and "," in "1,250.50" and the "/" in "15/01/2026" are part of the number --
        if classes[i] == "CS" and kinds[i - 1] == kinds[i + 1] == "N":
            kinds[i] = "N"
    # -- "%" and "$" stay on the side of a number where they are drawn, except that in Arabic, where
    # -- "15%" is drawn as "%15", one on the left was written after the number --
    for i, c in enumerate(classes):
        if c == "ET" and (
            "N" in kinds[max(i - 1, 0) : i] or ("AL" not in classes and "N" in kinds[i + 1 : i + 2])
        ):
            kinds[i] = "N"
    return "".join(kinds)


def _is_mostly_rtl(text: str) -> bool:
    rtl_count = len(_RE_RTL.findall(text))
    ltr_count = sum(unicodedata.bidirectional(char) == "L" for char in text)
    return rtl_count > ltr_count


def _is_mark(char: LTChar) -> bool:
    text = char.get_text()
    return bool(text) and all(unicodedata.category(c) == "Mn" for c in text)


def _center(char: Union[LTChar, None]) -> float:
    return (char.x0 + char.x1) / 2
