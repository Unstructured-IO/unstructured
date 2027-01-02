"""Provides operations related to the HTML table stored in `.metadata.text_as_html`.

Used during partitioning as well as chunking.
"""

from __future__ import annotations

import copy
import html
from functools import cached_property
from typing import TYPE_CHECKING, Iterator, Sequence, cast

from lxml import etree
from lxml.html import fragment_fromstring
from typing_extensions import TypeAlias

from unstructured.documents.html_sanitization import sanitize_html_tree

if TYPE_CHECKING:
    from lxml.html import HtmlElement

# -- (cell_text, colspan, rowspan) for one HTML `<td>` --
SpannedCell: TypeAlias = "tuple[str, int, int]"


def normalize_html_cell_text(cell: HtmlElement) -> str:
    """Return normalized cell text, treating a ``<br>`` as a word boundary.

    ``lxml.text_content()`` does not consistently insert whitespace for a line break; whether a
    space survives can depend on incidental source whitespace around the tag. Normalize that
    semantic boundary explicitly so compactified and source-preserving table HTML agree.
    """
    if next(cell.iterdescendants("br"), None) is None:
        return " ".join(cell.text_content().split())

    normalized_cell = copy.deepcopy(cell)
    for br in normalized_cell.xpath(".//br"):
        br.tail = f" {br.tail or ''}"
    return " ".join(normalized_cell.text_content().split())


def _format_td(cell_text: str, colspan: int = 1, rowspan: int = 1) -> str:
    """Format a single `<td>` element, escaping and normalizing `cell_text`.

    `colspan`/`rowspan` attributes are only omitted when they have their implicit default of 1, to
    minimize character overhead in the common no-span case. A `rowspan` of 0 is emitted since
    `rowspan="0"` is HTML's spelling for "span every remaining row".
    """
    # -- take care of things like '<' and '>' in the text --
    s = html.escape(cell_text)
    # -- substitute <br/> elements for line-feeds in the text --
    s = "<br/>".join(s.split("\n"))
    # -- normalize whitespace in cell --
    text = " ".join(s.split())

    attrs = ""
    if colspan > 1:
        attrs += f' colspan="{colspan}"'
    if rowspan != 1:
        attrs += f' rowspan="{rowspan}"'

    # -- emit void `<td/>` when cell text is empty string --
    return f"<td{attrs}>{text}</td>" if text else f"<td{attrs}/>"


def htmlify_matrix_of_cell_texts(matrix: Sequence[Sequence[str]]) -> str:
    """Form an HTML table from "rows" and "columns" of `matrix`.

    Character overhead is minimized:
    - No whitespace padding is added for human readability
    - No newlines ("\n") are added
    - No `<thead>`, `<tbody>`, or `<tfoot>` elements are used; we can't tell where those might be
      semantically appropriate anyway so at best they would consume unnecessary space and at worst
      would be misleading.
    """

    def iter_trs(rows_of_cell_strs: Sequence[Sequence[str]]) -> Iterator[str]:
        for row_cell_strs in rows_of_cell_strs:
            # -- suppress emission of rows with no cells --
            if not row_cell_strs:
                continue
            yield f"<tr>{''.join(_format_td(s) for s in row_cell_strs)}</tr>"

    return f"<table>{''.join(iter_trs(matrix))}</table>" if matrix else ""


def _tr_html(cells: Sequence[SpannedCell]) -> str:
    """Serialize one `<tr>` from `(cell_text, colspan, rowspan)` triples."""
    tds = (_format_td(text, colspan, rowspan) for text, colspan, rowspan in cells)
    return f"<tr>{''.join(tds)}</tr>"


def htmlify_matrix_of_spanned_cell_texts(matrix: Sequence[Sequence[SpannedCell]]) -> str:
    """Like `htmlify_matrix_of_cell_texts()` but each cell can also carry a colspan/rowspan.

    Each row of `matrix` is a sequence of `(cell_text, colspan, rowspan)` triples for each
    grid-position that is the top-left corner of a cell; a caller must omit any grid-position
    covered by an earlier cell's colspan/rowspan.
    """

    def iter_trs(rows: Sequence[Sequence[SpannedCell]]) -> Iterator[str]:
        for row in rows:
            # -- an empty row is a real grid-row fully covered by a prior row's rowspan, and must
            # -- still emit a `<tr>` to keep the rowspan's row-count accounting correct --
            yield _tr_html(row)

    return f"<table>{''.join(iter_trs(matrix))}</table>" if matrix else ""


def collapse_matrix_of_keyed_cells_to_spans(
    matrix: Sequence[Sequence[tuple[str, object]]],
) -> list[list[SpannedCell]]:
    """Collapse a full row/column grid of `(cell_text, merge_key)` cells into merged spans.

    `matrix` must cover every grid-position of the table, including ones covered by a merge.
    Grid-positions sharing an `==`-equal `merge_key` belong to the same merged region; give an
    unmerged position a `merge_key` unique to itself (e.g. a fresh `object()`). Only rectangular
    merged regions are supported.

    Returns one row per row of `matrix`, each holding a `(cell_text, colspan, rowspan)` triple for
    every cell that originates a region (or unmerged 1x1 cell); covered positions are omitted.
    """
    n_rows = len(matrix)
    consumed = [[False] * len(row) for row in matrix]
    spanned_rows: list[list[SpannedCell]] = []

    for r, row in enumerate(matrix):
        spanned_row: list[SpannedCell] = []
        for c, (text, key) in enumerate(row):
            if consumed[r][c]:
                continue
            consumed[r][c] = True

            # -- extend rightward while the merge-key matches --
            colspan = 1
            while c + colspan < len(row) and row[c + colspan][1] == key:
                consumed[r][c + colspan] = True
                colspan += 1

            # -- extend downward while the same colspan-wide run of merge-keys matches --
            rowspan = 1
            next_r = r + 1
            while next_r < n_rows:
                next_row = matrix[next_r]
                if c + colspan > len(next_row):
                    break
                if any(next_row[c + i][1] != key for i in range(colspan)):
                    break
                for i in range(colspan):
                    consumed[next_r][c + i] = True
                rowspan += 1
                next_r += 1

            spanned_row.append((text, colspan, rowspan))
        spanned_rows.append(spanned_row)

    return spanned_rows


class HtmlTable:
    """A `<table>` element."""

    def __init__(
        self,
        table: HtmlElement,
        header_row_idxs: set[int] | None = None,
        source_row_htmls: Sequence[str] | None = None,
        row_group_keys: Sequence[object] | None = None,
    ):
        self._table = table
        self._header_row_idxs = header_row_idxs or set()
        self._source_row_htmls = tuple(source_row_htmls or ())
        self._row_group_keys = tuple(row_group_keys or ())

    @classmethod
    def from_html_text(cls, html_text: str) -> HtmlTable:
        # -- root is always a `<table>` element so far but let's be robust --
        root = fragment_fromstring(html_text)
        tables = root.xpath("//table")
        if not tables:
            raise ValueError("`html_text` contains no `<table>` element")
        table = tables[0]
        # -- The source row HTML captured below is re-emitted as the repeated header of every
        # -- continuation chunk, so the tree is sanitized before anything is captured. --
        sanitize_html_tree(table)

        # -- capture header semantics, source row HTML, and row-group identity before
        # -- compactification strips those details --
        rows = cast("list[HtmlElement]", table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr"))
        source_row_htmls = tuple(etree.tostring(tr, encoding=str) for tr in rows)
        header_row_idxs = set()
        for idx, tr in enumerate(rows):
            cells = cast("list[HtmlElement]", tr.xpath("./th | ./td"))
            first_th_idx = next((i for i, cell in enumerate(cells) if cell.tag == "th"), None)
            has_blank_corner = first_th_idx is not None and all(
                cell.tag == "td" and not cell.text_content().strip()
                for cell in cells[:first_th_idx]
            )
            has_only_th_after_corner = first_th_idx is not None and all(
                cell.tag == "th" or (cell.tag == "td" and not cell.text_content().strip())
                for cell in cells[first_th_idx:]
            )
            if tr.getparent().tag == "thead" or (has_blank_corner and has_only_th_after_corner):
                header_row_idxs.add(idx)
        # -- row-group identity is each row's parent element (a `<thead>`/`<tbody>`/`<tfoot>`, or
        # -- the `<table>` itself); captured now since it survives `.drop_tag()` below --
        row_group_keys = tuple(tr.getparent() for tr in rows)

        # -- remove `<thead>`, `<tbody>`, and `<tfoot>` noise elements when present --
        noise_elements = table.xpath(".//thead | .//tbody | .//tfoot")
        for e in noise_elements:
            e.drop_tag()

        # -- normalize and compactify the HTML --
        for e in table.iter():
            # -- Strip cosmetic attributes like border="1", class="dataframe" added
            # -- by pandas.DataFrame.to_html(), style="text-align: right;", etc.
            # -- Preserve colspan/rowspan: they are structural, not cosmetic, and are
            # -- required to reconstruct merged-cell layout in chunk HTML.
            preserved = {k: e.attrib[k] for k in ("colspan", "rowspan") if k in e.attrib}
            e.attrib.clear()
            for k, v in preserved.items():
                e.attrib[k] = v

            # -- change any `<th>` elements to `<td>` so all cells have the same tag --
            if e.tag == "th":
                e.tag = "td"

            # -- normalize whitespace in element text; this removes indent whitespace before nested
            # -- elements and reduces whitespace between words to a single space.
            if e.text:
                e.text = " ".join(e.text.split())

            # -- normalize tails. A tail is the text between an element's closing tag and the
            # -- start of the next sibling. Pure-whitespace tails are pretty-printing noise and
            # -- can be dropped, but tails can also carry real content (e.g. mixed inline
            # -- markup like `<b>foo</b> bar <b>baz</b>` or text between `<br/>` tags), which
            # -- must be preserved.
            if e.tail:
                parts = e.tail.split()
                if not parts:
                    e.tail = None
                else:
                    prefix = " " if e.tail[0].isspace() else ""
                    suffix = " " if e.tail[-1].isspace() else ""
                    e.tail = prefix + " ".join(parts) + suffix

        return cls(
            table,
            header_row_idxs=header_row_idxs,
            source_row_htmls=source_row_htmls,
            row_group_keys=row_group_keys,
        )

    @cached_property
    def html(self) -> str:
        """The HTML-fragment for this `<table>` element, all on one line.

        Like: `<table><tr><td>foo</td></tr><tr><td>bar</td></tr></table>`

        The HTML contains no human-readability whitespace, attributes, or `<thead>`, `<tbody>`, or
        `<tfoot>` tags. It is made as compact as possible to maximize the semantic content in a
        given space. Zero rowspans are resolved to their original row-group boundary, since the
        group wrappers are absent from this representation.
        """
        return self._serialize(bound_final_group=False)

    @cached_property
    def chunk_html(self) -> str:
        """Bound zero spans even in the last group before joining or repeating chunks."""
        return self._serialize(bound_final_group=True)

    def _serialize(self, *, bound_final_group: bool) -> str:
        if not any(
            HtmlCell(cell).rowspan is None for cell in self._table.xpath("./tr/*[@rowspan]")
        ):
            return etree.tostring(self._table, encoding=str)

        rows = list(self.iter_rows())
        zero_spans: list[tuple[int, int, int]] = []
        group_key = object()
        remaining_rows = 0
        in_final_group = True
        for row_idx in range(len(rows) - 1, -1, -1):
            row = rows[row_idx]
            if row.row_group_key is not group_key:
                in_final_group = row_idx == len(rows) - 1
                group_key = row.row_group_key
                remaining_rows = 0
            remaining_rows += 1
            # In a standalone table, a zero span in the final group already ends correctly.
            if not bound_final_group and in_final_group:
                continue
            for cell_idx, cell in enumerate(row.iter_cells()):
                if cell.rowspan is None:
                    zero_spans.append((row_idx, cell_idx, remaining_rows))

        # -- Keep the working rows and their zero-span semantics for the table splitter. Only
        # -- the flattened serialization needs finite spans, including when the whole table fits.
        if not zero_spans:
            return etree.tostring(self._table, encoding=str)
        table = copy.deepcopy(self._table)
        table_rows = [list(row) for row in table.xpath("./tr")]
        for row_idx, cell_idx, rowspan in zero_spans:
            cell = table_rows[row_idx][cell_idx]
            if rowspan == 1:
                cell.attrib.pop("rowspan", None)
            else:
                cell.set("rowspan", str(rowspan))
        return etree.tostring(table, encoding=str)

    @cached_property
    def caption_html(self) -> str:
        """Like "<caption>Lab Panel</caption>"; the empty string when the table has no caption."""
        captions = cast("list[HtmlElement]", self._table.xpath("./caption"))
        return etree.tostring(captions[0], encoding=str, with_tail=False) if captions else ""

    @cached_property
    def caption_text(self) -> str:
        """The normalized text of the table `<caption>`, the empty string when there is none."""
        captions = cast("list[HtmlElement]", self._table.xpath("./caption"))
        return normalize_html_cell_text(captions[0]) if captions else ""

    def iter_rows(self) -> Iterator[HtmlRow]:
        rows = cast("list[HtmlElement]", self._table.xpath("./tr"))
        for idx, tr in enumerate(rows):
            source_html = self._source_row_htmls[idx] if idx < len(self._source_row_htmls) else None
            row_group_key = self._row_group_keys[idx] if idx < len(self._row_group_keys) else None
            yield HtmlRow(
                tr,
                is_header=(idx in self._header_row_idxs),
                source_html=source_html,
                row_group_key=row_group_key,
            )

    @cached_property
    def text(self) -> str:
        """The clean text for this table, with rows separated by blank lines."""
        parts: list[str] = []

        def _collect(element: HtmlElement) -> None:
            if element.text and (text := " ".join(element.text.split())):
                parts.append(text)
            for child in element:
                if isinstance(child.tag, str):
                    if child.tag in ("thead", "tbody", "tfoot"):
                        _collect(child)
                    elif child_text := " ".join(" ".join(child.itertext()).split()):
                        parts.append(child_text)
                if child.tail and (tail := " ".join(child.tail.split())):
                    parts.append(tail)

        _collect(self._table)
        return "\n\n".join(parts)


class HtmlRow:
    """A `<tr>` element."""

    def __init__(
        self,
        tr: HtmlElement,
        is_header: bool = False,
        source_html: str | None = None,
        row_group_key: object = None,
    ):
        self._tr = tr
        self._is_header = is_header
        self._source_html = source_html
        self._row_group_key = row_group_key

    @cached_property
    def html(self) -> str:
        """Like  "<tr><td>foo</td><td>bar</td></tr>"."""
        return etree.tostring(self._tr, encoding=str)

    def iter_cells(self) -> Iterator[HtmlCell]:
        for td in self._tr:
            yield HtmlCell(td)

    @property
    def is_header(self) -> bool:
        """True for a `<thead>` row or an all-`<th>` row after optional blank corner cells."""
        return self._is_header

    @property
    def source_html(self) -> str | None:
        """Original source `<tr>` HTML captured before compactification, when available."""
        return self._source_html

    @property
    def row_group_key(self) -> object:
        """Identity of this row's containing row-group, for `rowspan` grouping purposes.

        `None` when unknown (e.g. an `HtmlRow` constructed directly rather than via
        `HtmlTable.iter_rows()`), in which case all such rows are treated as one group.
        """
        return self._row_group_key

    def iter_cell_texts(self) -> Iterator[str]:
        """Generate contents of each cell of this row as a separate string.

        A cell that is empty or contains only whitespace does not generate a string.
        """
        return iter(self._cell_texts)

    @cached_property
    def _cell_texts(self) -> tuple[str, ...]:
        """Normalized text of each non-empty cell in this row.

        Computed once because chunking reads a row's cell texts several times: to see whether the
        row fits, to add it, and to form the chunk text.
        """
        return tuple(text for td in self._tr if (text := normalize_html_cell_text(td)))

    @cached_property
    def text_len(self) -> int:
        """Length of the normalized text, as it would appear in `element.text`."""
        return len(" ".join(self.iter_cell_texts()))

    @cached_property
    def max_rowspan(self) -> int | None:
        """Largest `rowspan` declared by any cell in this row, `1` when none span multiple rows.

        `None` when any cell in this row declares `rowspan="0"` (HTML's "span every remaining
        row"), whose finite reach depends on the original row-group boundary.
        """
        spans = [cell.rowspan for cell in self.iter_cells()]
        if any(span is None for span in spans):
            return None
        return max((span for span in spans if span is not None), default=1)

    def _clipped_tr(self, max_rowspan: int, *, max_zero_rowspan: int | None = None) -> HtmlElement:
        """A deep-copied `<tr>` with any over-reaching cell `rowspan` clipped to `max_rowspan`.

        `max_rowspan` is the number of rows, including this one, actually present starting here in
        the emitted fragment. Only an over-reaching cell's `rowspan` attribute is rewritten (or
        removed, when the correction is `1`); everything else is preserved unchanged. When
        supplied, `max_zero_rowspan` additionally bounds zero spans to their original row-group.
        """
        tr = copy.deepcopy(self._tr)
        for td in tr:
            rowspan = HtmlCell(td).rowspan
            bound = (
                min(max_rowspan, max_zero_rowspan)
                if rowspan is None and max_zero_rowspan is not None
                else max_rowspan
            )
            if rowspan is not None and rowspan <= bound:
                continue  # -- already fits; leave this cell untouched --
            if bound <= 1:
                td.attrib.pop("rowspan", None)
            else:
                td.attrib["rowspan"] = str(bound)
        return tr

    def html_clipped_to_rows(self, max_rowspan: int) -> str:
        """Serialize this row's `<tr>`, clipping any cell's `rowspan` down to `max_rowspan` when
        its declared value (or `rowspan="0"`, HTML's "spans every remaining row") would otherwise
        claim more rows than `max_rowspan` names. See `_clipped_tr()` for the clipping rules.
        """
        return etree.tostring(self._clipped_tr(max_rowspan), encoding=str)

    def row_clipped_to_rows(
        self, max_rowspan: int, *, max_zero_rowspan: int | None = None
    ) -> "HtmlRow":
        """This row, with any over-reaching cell `rowspan` clipped to `max_rowspan`, as a fresh
        `HtmlRow` -- for callers that need a row object rather than a serialized string.
        `max_zero_rowspan`, when supplied, separately bounds zero spans to their own row-group.
        """
        return HtmlRow(
            self._clipped_tr(max_rowspan, max_zero_rowspan=max_zero_rowspan),
            is_header=self._is_header,
            source_html=self._source_html,
            row_group_key=self._row_group_key,
        )


class HtmlCell:
    """A `<td>` element."""

    def __init__(self, td: HtmlElement):
        self._td = td

    @cached_property
    def html(self) -> str:
        """Like  "<td>foo bar baz</td>"."""
        if self.text:
            return etree.tostring(self._td, encoding=str)
        # -- `rowspan` is `None` for `rowspan="0"` (span every remaining row), and
        # -- `_format_td()` emits it as `rowspan="0"`; `or 1` would downgrade to one row.
        return _format_td("", self.colspan, 0 if self.rowspan is None else self.rowspan)

    @cached_property
    def text(self) -> str:
        """Text inside `<td>` element, empty string when no text."""
        return normalize_html_cell_text(self._td)

    @cached_property
    def rowspan(self) -> int | None:
        """Declared `rowspan` for this cell, `1` when absent or unparseable.

        `None` for `rowspan="0"`, HTML's spelling for "spans every remaining row in the
        containing row group." Callers use `HtmlRow.row_group_key` to resolve that boundary.
        """
        try:
            value = int(self._td.attrib.get("rowspan", 1))
        except (TypeError, ValueError):
            return 1
        return None if value == 0 else max(1, value)

    @cached_property
    def colspan(self) -> int:
        """Declared `colspan` for this cell, `1` when absent, unparseable, or non-positive.

        Unlike `rowspan`, HTML gives `colspan="0"` no special "spans every remaining column"
        meaning, so it is simply treated as the default of `1`.
        """
        try:
            value = int(self._td.attrib.get("colspan", 1))
        except (TypeError, ValueError):
            return 1
        return max(1, value)
