"""Provides operations related to the HTML table stored in `.metadata.text_as_html`.

Used during partitioning as well as chunking.
"""

from __future__ import annotations

import copy
import html
import re
from functools import cached_property
from itertools import product
from typing import TYPE_CHECKING, Iterator, Sequence, cast

from bs4 import BeautifulSoup
from lxml import etree
from lxml.html import fragment_fromstring
from lxml.html.defs import block_tags
from typing_extensions import TypeAlias

from unstructured.documents.html_sanitization import sanitize_html_tree

if TYPE_CHECKING:
    from lxml.html import HtmlElement

# -- (cell_text, colspan, rowspan) for one HTML `<td>` --
SpannedCell: TypeAlias = "tuple[str, int, int]"

_TEXT_BOUNDARY_TAGS = (block_tags - {"del", "ins"}) | {
    "article",
    "aside",
    "br",
    "details",
    "dialog",
    "figcaption",
    "figure",
    "footer",
    "header",
    "main",
    "nav",
    "section",
    "summary",
}


def _input_value_is_text(element: HtmlElement) -> bool:
    """Match the converter's distinction between form-field values and selectable options."""
    classes = element.get("class", "").split()
    if classes:
        if classes[0] == "FormFieldValue":
            return True
        if classes[0] in ("Checkbox", "RadioButton"):
            return False
    return element.get("type", "").lower() not in ("checkbox", "radio")


def _plain_text_from_embedded_markup(text: str, *, preserve_literals: bool = False) -> str:
    """Use the ontology producer's plain-text interpretation of a collapsed subtree."""
    if "<" not in text or ">" not in text:
        return text
    # Old producers used the parser reading even when it dropped a trailing "<LOQ"
    # or "x<y". Match that reading, but protect incomplete tags when rendering.
    markup = re.sub(r"<(?![^<>]*>)", "&lt;", text) if preserve_literals else text
    parsed = BeautifulSoup(markup, "html.parser")
    # The producer can collapse elements outside lxml's tag list (e.g. bdi).
    # Require an explicit closing tag for non-void elements so List<String>
    # stays literal. The whole-table comparison below decides whether to use this reading.
    elements = parsed.find_all(True)
    lower = text.lower()
    if not elements or any(
        not element.is_empty_element and f"</{element.name}>" not in lower for element in elements
    ):
        return text
    return parsed.get_text()


def _embedded_element_text(element: HtmlElement, *, preserve_literals: bool = False) -> str:
    """Use v2's lossless reading only within the whole-table text match."""
    text = element.text or ""
    if "<" in text and (plain := element.get("data-unstructured-plain-text")) is not None:
        return plain
    return _plain_text_from_embedded_markup(text, preserve_literals=preserve_literals)


def normalize_html_cell_text(
    cell: HtmlElement,
    *,
    add_img_alt_text: bool = True,
    strip_embedded_markup: bool = False,
) -> str:
    """Normalize retained HTML text without joining separate blocks or splitting inline values.

    Cells and table-level content share the same extraction rules. Generic input values and image
    alt text contribute their semantic values, unless image descriptions were excluded by the
    producer. Checkbox/radio values, comments and processing instructions do not contribute text.
    """

    def iter_text(element: HtmlElement) -> Iterator[str]:
        """Yield text in document order, including semantic word boundaries."""
        if not isinstance(element.tag, str):
            return
        boundary = element.tag in _TEXT_BOUNDARY_TAGS
        if boundary:
            yield " "
        attribute = {"input": "value", "img": "alt"}.get(element.tag)
        if (
            attribute
            and (element.tag != "img" or add_img_alt_text)
            and (element.tag != "input" or _input_value_is_text(element))
            and (value := element.get(attribute))
        ):
            yield f" {value} "
        if element.text:
            yield (_embedded_element_text(element) if strip_embedded_markup else element.text)
        for child in element:
            yield from iter_text(child)
            if child.tail:
                yield (
                    _plain_text_from_embedded_markup(child.tail)
                    if strip_embedded_markup
                    else child.tail
                )
        if boundary:
            yield " "

    return " ".join("".join(iter_text(cell)).split())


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
        filtered_text: str | None = None,
        requires_text_only: bool = False,
        add_img_alt_text: bool = True,
    ):
        self._table = table
        self._header_row_idxs = header_row_idxs or set()
        self._source_row_htmls = tuple(source_row_htmls or ())
        self._row_group_keys = tuple(row_group_keys or ())
        self.filtered_text = filtered_text
        self.requires_text_only = requires_text_only
        self.add_img_alt_text = add_img_alt_text

    @classmethod
    def from_html_text(cls, html_text: str, *, source_text: str | None = None) -> HtmlTable:
        # -- root is always a `<table>` element so far but let's be robust --
        root = fragment_fromstring(html_text)
        tables = root.xpath("//table")
        if not tables:
            raise ValueError("`html_text` contains no `<table>` element")
        table = tables[0]
        # -- The source row HTML captured below is re-emitted as the repeated header of every
        # -- continuation chunk, so the tree is sanitized before anything is captured. --
        # Sanitization unwraps templates. Discard inert content first but retain visible tails.
        ignored = table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")
        has_ignored_row_content = any(
            child.tag not in ("td", "th") and isinstance(child.tag, str)
            for row in ignored
            for child in row
        )
        # Prefer the sanitized tree. Some saved tables counted row-level template
        # text in the source. Keep that reading only for matching, never for output.
        policy_tables = [table]
        if (
            has_ignored_row_content
            and table.xpath(".//tr/template")
            and table.xpath(".//img[@alt]")
        ):
            legacy = copy.deepcopy(table)
            for inert in legacy.xpath(".//script | .//style | .//template[not(parent::tr)]"):
                inert.drop_tree()
            policy_tables.append(legacy)
        for template in table.xpath(".//template"):
            template.drop_tree()
        sanitize_html_tree(table)

        # -- Safe ontology HTML may contain escaped markup from a collapsed subtree, while
        # -- Table.text contains its plain text. Select that interpretation, and the image-text
        # -- policy, only when the complete table agrees with the producer's complete text.
        # -- Unknown selections retain the source text; escaped text is never inserted as DOM.
        add_img_alt_text = True
        preserve_source_text = False
        requires_text_only = False
        has_embedded_markup = any(
            (element.text and _embedded_element_text(element) != element.text)
            or (element.tail and _plain_text_from_embedded_markup(element.tail) != element.tail)
            for element in table.iter()
            if isinstance(element.tag, str)
        )
        if source_text is not None and (
            table.xpath(".//img[normalize-space(@alt)]") or has_embedded_markup
        ):
            text = "".join(source_text.split())
            policies = ((True, False), (False, False), (True, True), (False, True))
            for policy_table, (include_alt, strip_markup) in product(policy_tables, policies):
                candidate = normalize_html_cell_text(
                    policy_table,
                    add_img_alt_text=include_alt,
                    strip_embedded_markup=strip_markup,
                )
                if text != "".join(candidate.split()):
                    continue
                add_img_alt_text = include_alt
                if strip_markup:
                    for element in table.iter():
                        if not isinstance(element.tag, str):
                            continue
                        if element.text:
                            element.text = _embedded_element_text(element, preserve_literals=True)
                        if element.tail:
                            element.tail = _plain_text_from_embedded_markup(
                                element.tail, preserve_literals=True
                            )
                break
            else:
                preserve_source_text = True
                requires_text_only = True

        # Repeated headers need the same text interpretation as the first chunk, but
        # still need the source row structure before compacting the working table.
        rows = cast("list[HtmlElement]", table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr"))
        source_row_htmls = tuple(etree.tostring(tr, encoding=str) for tr in rows)

        # -- exclude ignored row children from working HTML as well as cell-text sizing; the
        # -- original row markup remains available in `source_row_htmls` --
        for tr in rows:
            if (tr.text or "").strip():
                has_ignored_row_content = True
            tr.text = None
            for child in list(tr):
                if (child.tail or "").strip():
                    has_ignored_row_content = True
                child.tail = None
                if child.tag not in ("td", "th"):
                    if normalize_html_cell_text(child) or (child.tail and child.tail.strip()):
                        has_ignored_row_content = True
                    tr.remove(child)

        # -- Preserve table-level text and child tails in document order, while each row still
        # -- contributes only its retained cells. Hidden bodies are excluded; their tails remain.
        filtered_text = None
        if has_ignored_row_content and not preserve_source_text:
            retained = copy.deepcopy(table)
            for row in retained.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr"):
                row.text = None
                for cell in row:
                    cell.tail = None
            for hidden in retained.xpath(".//script | .//style | .//template"):
                hidden.drop_tree()
            filtered_text = normalize_html_cell_text(retained, add_img_alt_text=add_img_alt_text)
        header_row_idxs = set()
        for idx, tr in enumerate(rows):
            cells = cast("list[HtmlElement]", tr.xpath("./th | ./td"))
            first_th_idx = next((i for i, cell in enumerate(cells) if cell.tag == "th"), None)
            has_blank_corner = first_th_idx is not None and all(
                cell.tag == "td"
                and not normalize_html_cell_text(cell, add_img_alt_text=add_img_alt_text)
                for cell in cells[:first_th_idx]
            )
            has_only_th_after_corner = first_th_idx is not None and all(
                cell.tag == "th"
                or (
                    cell.tag == "td"
                    and not normalize_html_cell_text(cell, add_img_alt_text=add_img_alt_text)
                )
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
            text_attribute = {"input": "value", "img": "alt"}.get(e.tag)
            if text_attribute and text_attribute in e.attrib:
                preserved[text_attribute] = e.attrib[text_attribute]
            if e.tag == "input":
                # -- Input types and ontology classes select text semantics, not presentation.
                # -- Keep checked state alongside the option's type/value in emitted HTML.
                for attribute in ("type", "checked"):
                    if attribute in e.attrib:
                        preserved[attribute] = e.attrib[attribute]
                classes = e.get("class", "").split()
                if classes and classes[0] in ("FormFieldValue", "Checkbox", "RadioButton"):
                    preserved["class"] = classes[0]
            e.attrib.clear()
            for k, v in preserved.items():
                e.attrib[k] = v

            # -- change any `<th>` elements to `<td>` so all cells have the same tag --
            if e.tag == "th":
                e.tag = "td"

            # -- normalize whitespace in element text; this removes indent whitespace before nested
            # -- elements and reduces whitespace between words to a single space.
            if e.text:
                parts = e.text.split()
                inline = e.tag not in _TEXT_BOUNDARY_TAGS
                if not parts:
                    # -- Keep the existing explicit closing tag for whitespace-only blocks,
                    # -- including the empty tables emitted by Pandas. --
                    e.text = " " if inline else ""
                else:
                    prefix = " " if inline and e.text[0].isspace() else ""
                    inline_child = len(e) > 0 and e[0].tag not in _TEXT_BOUNDARY_TAGS
                    suffix = " " if (inline or inline_child) and e.text[-1].isspace() else ""
                    e.text = prefix + " ".join(parts) + suffix

            # -- Normalize tails without joining adjacent inline words. Whitespace around block
            # -- elements is indentation; between inline elements it can be a word boundary.
            if e.tail:
                parts = e.tail.split()
                if not parts:
                    next_sibling = e.getnext()
                    parent = e.getparent()
                    inline_gap = e.tag not in _TEXT_BOUNDARY_TAGS and (
                        (next_sibling is not None and next_sibling.tag not in _TEXT_BOUNDARY_TAGS)
                        or (
                            next_sibling is None
                            and parent is not None
                            and parent.tag not in _TEXT_BOUNDARY_TAGS
                        )
                    )
                    e.tail = " " if inline_gap else None
                else:
                    prefix = " " if e.tail[0].isspace() else ""
                    suffix = " " if e.tail[-1].isspace() else ""
                    e.tail = prefix + " ".join(parts) + suffix

        return cls(
            table,
            header_row_idxs=header_row_idxs,
            source_row_htmls=source_row_htmls,
            row_group_keys=row_group_keys,
            filtered_text=filtered_text,
            requires_text_only=requires_text_only,
            add_img_alt_text=add_img_alt_text,
        )

    @cached_property
    def html(self) -> str:
        """The HTML-fragment for this `<table>` element, all on one line.

        Like: `<table><tr><td>foo</td></tr><tr><td>bar</td></tr></table>`

        Cosmetic whitespace and attributes, and `<thead>`, `<tbody>`, and `<tfoot>` wrappers are
        removed. Cell spans, input semantics, image alt text, and semantic whitespace are retained.
        Compactification keeps as much semantic content as possible in a chunking window.
        """
        table = self._table
        keys = self._row_group_keys
        if any(key is not keys[0] for key in keys) and any(
            HtmlCell(cell).rowspan is None for cell in table.iterfind("tr/td[@rowspan]")
        ):
            # -- Flattening row groups would extend a zero rowspan into the next group.
            # -- Keep the original rows intact for the splitter. --
            table = copy.deepcopy(table)
            rows = table.findall("tr")
            group_end = len(keys)
            for i in range(len(keys) - 2, -1, -1):
                if keys[i] is not keys[i + 1]:
                    group_end = i + 1
                if group_end == len(keys):
                    continue
                for cell in rows[i].iterfind("td[@rowspan]"):
                    if HtmlCell(cell).rowspan is not None:
                        continue
                    if group_end == i + 1:
                        del cell.attrib["rowspan"]
                    else:
                        cell.set("rowspan", str(group_end - i))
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
        if not captions:
            return ""
        return normalize_html_cell_text(captions[0], add_img_alt_text=self.add_img_alt_text)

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
                add_img_alt_text=self.add_img_alt_text,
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
        add_img_alt_text: bool = True,
    ):
        self._tr = tr
        self._is_header = is_header
        self._source_html = source_html
        self._row_group_key = row_group_key
        self._add_img_alt_text = add_img_alt_text

    @cached_property
    def html(self) -> str:
        """Like  "<tr><td>foo</td><td>bar</td></tr>"."""
        return etree.tostring(self._tr, encoding=str)

    def iter_cells(self) -> Iterator[HtmlCell]:
        for td in self._tr.iterchildren("td", "th"):
            yield HtmlCell(td, add_img_alt_text=self._add_img_alt_text)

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
        return tuple(
            text
            for td in self._tr.iterchildren("td", "th")
            if (text := normalize_html_cell_text(td, add_img_alt_text=self._add_img_alt_text))
        )

    @cached_property
    def text_len(self) -> int:
        """Length of the normalized text, as it would appear in `element.text`."""
        return len(" ".join(self.iter_cell_texts()))

    @cached_property
    def max_rowspan(self) -> int | None:
        """Largest `rowspan` declared by any cell in this row, `1` when none span multiple rows.

        `None` when any cell in this row declares `rowspan="0"` (HTML's "span every remaining
        row"), since it reaches farther than any positive count could name.
        """
        spans = [cell.rowspan for cell in self.iter_cells()]
        if any(span is None for span in spans):
            return None
        return max((span for span in spans if span is not None), default=1)

    def _clipped_tr(self, max_rowspan: int) -> HtmlElement:
        """A deep-copied `<tr>` with any over-reaching cell `rowspan` clipped to `max_rowspan`.

        `max_rowspan` is the number of rows, including this one, actually present starting here in
        the emitted fragment. Only an over-reaching cell's `rowspan` attribute is rewritten (or
        removed, when the correction is `1`); everything else is preserved unchanged.
        """
        tr = copy.deepcopy(self._tr)
        for td in tr.iterchildren("td", "th"):
            rowspan = HtmlCell(td).rowspan
            if rowspan is not None and rowspan <= max_rowspan:
                continue  # -- already fits; leave this cell untouched --
            if max_rowspan <= 1:
                td.attrib.pop("rowspan", None)
            else:
                td.attrib["rowspan"] = str(max_rowspan)
        return tr

    def html_clipped_to_rows(self, max_rowspan: int) -> str:
        """Serialize this row's `<tr>`, clipping any cell's `rowspan` down to `max_rowspan` when
        its declared value (or `rowspan="0"`, HTML's "spans every remaining row") would otherwise
        claim more rows than `max_rowspan` names. See `_clipped_tr()` for the clipping rules.
        """
        return etree.tostring(self._clipped_tr(max_rowspan), encoding=str)

    def row_clipped_to_rows(self, max_rowspan: int) -> "HtmlRow":
        """This row, with any over-reaching cell `rowspan` clipped to `max_rowspan`, as a fresh
        `HtmlRow` -- for callers that need a row object rather than a serialized string.
        """
        return HtmlRow(
            self._clipped_tr(max_rowspan),
            is_header=self._is_header,
            source_html=self._source_html,
            row_group_key=self._row_group_key,
            add_img_alt_text=self._add_img_alt_text,
        )


class HtmlCell:
    """A `<td>` element."""

    def __init__(self, td: HtmlElement, *, add_img_alt_text: bool = True):
        self._td = td
        self._add_img_alt_text = add_img_alt_text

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
        return normalize_html_cell_text(self._td, add_img_alt_text=self._add_img_alt_text)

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
