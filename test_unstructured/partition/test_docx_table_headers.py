"""Offline unit tests for DOCX `<w:tblHeader/>` table header preservation and chunking."""

from __future__ import annotations

import io
from collections.abc import Iterator, Sequence
from typing import Any, overload

import docx
import pytest
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import _Row

from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import chunk_by_title
from unstructured.common.html_table import HtmlTable, SpannedCell
from unstructured.documents.elements import Table, TableChunk
from unstructured.partition.docx import _leading_header_row_count, partition_docx


def _mark_row_header(row: _Row, val: str | None = None) -> None:
    """Append a `<w:tblHeader>` element (with optional `w:val`) to `row`'s `<w:trPr>`."""
    tr_pr = row._tr.get_or_add_trPr()
    tbl_header = OxmlElement("w:tblHeader")
    if val is not None:
        tbl_header.set(qn("w:val"), val)
    tr_pr.append(tbl_header)


def _docx_bytes(document: Any) -> io.BytesIO:
    """Serialize an in-memory `python-docx` Document into a seeked `BytesIO` stream."""
    buf = io.BytesIO()
    document.save(buf)
    buf.seek(0)
    return buf


def _partition_single_table(document: Any, **kwargs: Any) -> Table:
    """Partition an in-memory DOCX containing one table and return that `Table` element."""
    elements = partition_docx(file=_docx_bytes(document), **kwargs)
    tables = [e for e in elements if isinstance(e, Table)]
    assert len(tables) == 1
    return tables[0]


def test_single_row_tbl_header_emits_thead_th_and_tbody_td():
    """A leading `<w:tblHeader/>` row renders as `<thead><tr><th>...` followed by `<tbody>`."""
    doc = docx.Document()
    table = doc.add_table(rows=3, cols=2)
    _mark_row_header(table.rows[0])
    table.cell(0, 0).text = "Metric"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Revenue"
    table.cell(1, 1).text = "100"
    table.cell(2, 0).text = "Margin"
    table.cell(2, 1).text = "25%"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.text == "Metric Value Revenue 100 Margin 25%"
    assert table_el.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>Metric</th><th>Value</th></tr></thead>"
        "<tbody>"
        "<tr><td>Revenue</td><td>100</td></tr>"
        "<tr><td>Margin</td><td>25%</td></tr>"
        "</tbody>"
        "</table>"
    )


@pytest.mark.parametrize("val", [None, "1", "true", "TRUE", "on", " ON "])
def test_tbl_header_truthy_ooxml_values_enable_header_row(val: str | None):
    """OOXML `ST_OnOff` truthy values (and omitted `w:val`) mark the row as a header."""
    doc = docx.Document()
    table = doc.add_table(rows=2, cols=2)
    _mark_row_header(table.rows[0], val=val)
    table.cell(0, 0).text = "H1"
    table.cell(0, 1).text = "H2"
    table.cell(1, 0).text = "B1"
    table.cell(1, 1).text = "B2"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>H1</th><th>H2</th></tr></thead>"
        "<tbody><tr><td>B1</td><td>B2</td></tr></tbody>"
        "</table>"
    )


@pytest.mark.parametrize("val", ["0", "false", "FALSE", "off", " OFF ", "", "invalid"])
def test_tbl_header_falsy_or_invalid_ooxml_values_keep_flat_table(val: str):
    """Explicitly disabled or malformed `w:val` values do not emit `<thead>`/`<th>`."""
    doc = docx.Document()
    table = doc.add_table(rows=2, cols=2)
    _mark_row_header(table.rows[0], val=val)
    table.cell(0, 0).text = "A1"
    table.cell(0, 1).text = "A2"
    table.cell(1, 0).text = "B1"
    table.cell(1, 1).text = "B2"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.metadata.text_as_html == (
        "<table><tr><td>A1</td><td>A2</td></tr><tr><td>B1</td><td>B2</td></tr></table>"
    )


def test_duplicate_tbl_header_elements_use_last_declaration():
    """If `<w:trPr>` repeats `<w:tblHeader>`, the last declaration determines the row state."""
    doc_disabled_last = docx.Document()
    t1 = doc_disabled_last.add_table(rows=2, cols=1)
    _mark_row_header(t1.rows[0], val="1")
    _mark_row_header(t1.rows[0], val="0")
    t1.cell(0, 0).text = "Row0"
    t1.cell(1, 0).text = "Row1"

    el1 = _partition_single_table(doc_disabled_last, infer_table_structure=True)
    assert el1.metadata.text_as_html == (
        "<table><tr><td>Row0</td></tr><tr><td>Row1</td></tr></table>"
    )

    doc_enabled_last = docx.Document()
    t2 = doc_enabled_last.add_table(rows=2, cols=1)
    _mark_row_header(t2.rows[0], val="false")
    _mark_row_header(t2.rows[0], val="true")
    t2.cell(0, 0).text = "Row0"
    t2.cell(1, 0).text = "Row1"

    el2 = _partition_single_table(doc_enabled_last, infer_table_structure=True)
    assert el2.metadata.text_as_html == (
        "<table><thead><tr><th>Row0</th></tr></thead><tbody><tr><td>Row1</td></tr></tbody></table>"
    )


def test_multi_row_compound_header_preserves_colspan_and_rowspan_in_thead():
    """A 2-row header with merges keeps its `colspan`/`rowspan` geometry inside `<thead>`."""
    doc = docx.Document()
    table = doc.add_table(rows=3, cols=3)
    _mark_row_header(table.rows[0])
    _mark_row_header(table.rows[1])

    table.cell(0, 0).merge(table.cell(1, 0)).text = "Region"
    table.cell(0, 1).merge(table.cell(0, 2)).text = "FY2026"
    table.cell(1, 1).text = "Q1"
    table.cell(1, 2).text = "Q2"
    table.cell(2, 0).text = "APAC"
    table.cell(2, 1).text = "42"
    table.cell(2, 2).text = "58"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.metadata.text_as_html == (
        "<table>"
        "<thead>"
        '<tr><th rowspan="2">Region</th><th colspan="2">FY2026</th></tr>'
        "<tr><th>Q1</th><th>Q2</th></tr>"
        "</thead>"
        "<tbody>"
        "<tr><td>APAC</td><td>42</td><td>58</td></tr>"
        "</tbody>"
        "</table>"
    )
    html_table = HtmlTable.from_html_text(table_el.metadata.text_as_html)
    assert [row.is_header for row in html_table.iter_rows()] == [True, True, False]


def test_non_contiguous_tbl_header_rows_are_ignored_per_ooxml_spec():
    """Per ECMA-376 section 17.4.49, only a contiguous prefix starting at row 0 forms `<thead>`."""
    # Case 1: header only on row 1 (not starting at row 0) -> no thead at all
    doc_middle = docx.Document()
    t_middle = doc_middle.add_table(rows=3, cols=2)
    _mark_row_header(t_middle.rows[1])
    for r in range(3):
        t_middle.cell(r, 0).text = f"R{r}C0"
        t_middle.cell(r, 1).text = f"R{r}C1"

    el_middle = _partition_single_table(doc_middle, infer_table_structure=True)
    assert el_middle.metadata.text_as_html == (
        "<table>"
        "<tr><td>R0C0</td><td>R0C1</td></tr>"
        "<tr><td>R1C0</td><td>R1C1</td></tr>"
        "<tr><td>R2C0</td><td>R2C1</td></tr>"
        "</table>"
    )

    # Case 2: row 0 and row 2 marked as header, row 1 is not -> only row 0 in thead
    doc_split = docx.Document()
    t_split = doc_split.add_table(rows=4, cols=1)
    _mark_row_header(t_split.rows[0])
    _mark_row_header(t_split.rows[2])
    for r in range(4):
        t_split.cell(r, 0).text = f"Row{r}"

    el_split = _partition_single_table(doc_split, infer_table_structure=True)
    assert el_split.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>Row0</th></tr></thead>"
        "<tbody>"
        "<tr><td>Row1</td></tr>"
        "<tr><td>Row2</td></tr>"
        "<tr><td>Row3</td></tr>"
        "</tbody>"
        "</table>"
    )


def test_vmerge_crossing_header_body_boundary_trims_header_prefix():
    """A vertical merge crossing from header into body trims `<thead>` so spans stay valid HTML."""
    # Case 1: Row 0 (header) merges into Row 1 (body) -> trims header prefix to 0
    doc_row0_cross = docx.Document()
    t1 = doc_row0_cross.add_table(rows=3, cols=2)
    _mark_row_header(t1.rows[0])
    t1.cell(0, 0).merge(t1.cell(1, 0)).text = "Merged"
    t1.cell(0, 1).text = "H1"
    t1.cell(1, 1).text = "B1"
    t1.cell(2, 0).text = "C0"
    t1.cell(2, 1).text = "C1"

    el1 = _partition_single_table(doc_row0_cross, infer_table_structure=True)
    assert el1.metadata.text_as_html == (
        "<table>"
        '<tr><td rowspan="2">Merged</td><td>H1</td></tr>'
        "<tr><td>B1</td></tr>"
        "<tr><td>C0</td><td>C1</td></tr>"
        "</table>"
    )

    # Case 2: Row 0 (header) is clean, Row 1 (header) merges into Row 2 (body) -> trims to 1
    doc_row1_cross = docx.Document()
    t2 = doc_row1_cross.add_table(rows=3, cols=2)
    _mark_row_header(t2.rows[0])
    _mark_row_header(t2.rows[1])
    t2.cell(0, 0).text = "TopLeft"
    t2.cell(0, 1).text = "TopRight"
    t2.cell(1, 0).merge(t2.cell(2, 0)).text = "Group"
    t2.cell(1, 1).text = "Sub1"
    t2.cell(2, 1).text = "Sub2"

    el2 = _partition_single_table(doc_row1_cross, infer_table_structure=True)
    assert el2.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>TopLeft</th><th>TopRight</th></tr></thead>"
        "<tbody>"
        '<tr><td rowspan="2">Group</td><td>Sub1</td></tr>'
        "<tr><td>Sub2</td></tr>"
        "</tbody>"
        "</table>"
    )


def test_full_width_vertical_merge_inside_multi_row_header_keeps_empty_tr():
    """A 2-row header whose second row is entirely covered by a rowspan retains its `<tr></tr>`."""
    doc = docx.Document()
    table = doc.add_table(rows=3, cols=2)
    _mark_row_header(table.rows[0])
    _mark_row_header(table.rows[1])
    table.cell(0, 0).merge(table.cell(1, 1)).text = "Banner"
    table.cell(2, 0).text = "Left"
    table.cell(2, 1).text = "Right"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.metadata.text_as_html == (
        "<table>"
        '<thead><tr><th colspan="2" rowspan="2">Banner</th></tr><tr></tr></thead>'
        "<tbody><tr><td>Left</td><td>Right</td></tr></tbody>"
        "</table>"
    )


def test_all_header_table_omits_tbody_and_chunks_safely():
    """A table where every row is marked `<w:tblHeader/>` omits `<tbody>` and chunks cleanly."""
    doc = docx.Document()
    table = doc.add_table(rows=2, cols=2)
    _mark_row_header(table.rows[0])
    _mark_row_header(table.rows[1])
    table.cell(0, 0).text = "Header Alpha One"
    table.cell(0, 1).text = "Header Beta Two"
    table.cell(1, 0).text = "Subheader Gamma Three"
    table.cell(1, 1).text = "Subheader Delta Four"

    table_el = _partition_single_table(doc, infer_table_structure=True)
    assert table_el.metadata.text_as_html == (
        "<table><thead>"
        "<tr><th>Header Alpha One</th><th>Header Beta Two</th></tr>"
        "<tr><th>Subheader Gamma Three</th><th>Subheader Delta Four</th></tr>"
        "</thead></table>"
    )

    chunks = chunk_elements([table_el], max_characters=80, repeat_table_headers=True)
    assert len(chunks) >= 1
    assert all(isinstance(c, (Table, TableChunk)) for c in chunks)


def test_infer_table_structure_false_still_omits_text_as_html():
    """Disabling `infer_table_structure` leaves `text_as_html` as `None` even with `w:tblHeader`."""
    doc = docx.Document()
    table = doc.add_table(rows=2, cols=2)
    _mark_row_header(table.rows[0])
    table.cell(0, 0).text = "Col1"
    table.cell(0, 1).text = "Col2"
    table.cell(1, 0).text = "Val1"
    table.cell(1, 1).text = "Val2"

    table_el = _partition_single_table(doc, infer_table_structure=False)
    assert table_el.text == "Col1 Col2 Val1 Val2"
    assert table_el.metadata.text_as_html is None


def test_chunk_elements_repeats_docx_tbl_header_on_continuation_chunks():
    """End-to-end: `partition_docx` `<w:tblHeader/>` enables `repeat_table_headers=True`."""
    doc = docx.Document()
    table = doc.add_table(rows=6, cols=2)
    _mark_row_header(table.rows[0])
    table.cell(0, 0).text = "Account"
    table.cell(0, 1).text = "Balance"
    for idx in range(1, 6):
        table.cell(idx, 0).text = f"Department-{idx:02d}"
        table.cell(idx, 1).text = f"${idx * 1000},000"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    repeated = chunk_elements([table_el], max_characters=100, repeat_table_headers=True)
    assert len(repeated) >= 2
    assert all(isinstance(chunk, TableChunk) for chunk in repeated)
    assert repeated[0].metadata.num_carried_over_header_rows == 0
    for cont_chunk in repeated[1:]:
        assert cont_chunk.metadata.is_continuation is True
        assert cont_chunk.metadata.num_carried_over_header_rows == 1
        assert "Account" in cont_chunk.text
        assert "Balance" in cont_chunk.text
        assert cont_chunk.metadata.text_as_html is not None
        assert "<th>Account</th><th>Balance</th>" in cont_chunk.metadata.text_as_html

    unrepeated = chunk_elements([table_el], max_characters=100, repeat_table_headers=False)
    assert len(unrepeated) >= 2
    for cont_chunk in unrepeated[1:]:
        assert cont_chunk.metadata.num_carried_over_header_rows == 0
        assert "Account" not in cont_chunk.text


def test_chunk_by_title_repeats_multi_row_docx_header_via_partition_docx():
    """End-to-end `partition_docx` with `chunking_strategy='by_title'` and repeated headers."""
    doc = docx.Document()
    table = doc.add_table(rows=7, cols=3)
    _mark_row_header(table.rows[0])
    _mark_row_header(table.rows[1])

    table.cell(0, 0).merge(table.cell(1, 0)).text = "Unit"
    table.cell(0, 1).merge(table.cell(0, 2)).text = "2026"
    table.cell(1, 1).text = "H1"
    table.cell(1, 2).text = "H2"
    for r in range(2, 7):
        table.cell(r, 0).text = f"Division-{r}"
        table.cell(r, 1).text = f"{r * 10}M"
        table.cell(r, 2).text = f"{r * 12}M"

    chunks = partition_docx(
        file=_docx_bytes(doc),
        infer_table_structure=True,
        chunking_strategy="by_title",
        max_characters=90,
        repeat_table_headers=True,
    )

    assert len(chunks) >= 2
    assert all(isinstance(chunk, TableChunk) for chunk in chunks)
    assert chunks[0].metadata.num_carried_over_header_rows == 0
    for cont_chunk in chunks[1:]:
        assert cont_chunk.metadata.is_continuation is True
        assert cont_chunk.metadata.num_carried_over_header_rows == 2
        assert "Unit" in cont_chunk.text
        assert "2026" in cont_chunk.text
        assert "H1" in cont_chunk.text
        assert "H2" in cont_chunk.text
        assert cont_chunk.metadata.text_as_html is not None
        assert (
            '<th rowspan="2">Unit</th><th colspan="2">2026</th>' in cont_chunk.metadata.text_as_html
        )


def test_table_without_tbl_header_does_not_repeat_rows_when_chunked():
    """Backward compatibility: tables without `<w:tblHeader/>` never fabricate repeated headers."""
    doc = docx.Document()
    table = doc.add_table(rows=6, cols=2)
    table.cell(0, 0).text = "FirstCol"
    table.cell(0, 1).text = "SecondCol"
    for idx in range(1, 6):
        table.cell(idx, 0).text = f"Record-{idx:02d}"
        table.cell(idx, 1).text = f"Payload-{idx:02d}"

    table_el = _partition_single_table(doc, infer_table_structure=True)
    chunks = chunk_by_title([table_el], max_characters=120, repeat_table_headers=True)

    assert len(chunks) >= 2
    for cont_chunk in chunks[1:]:
        assert cont_chunk.metadata.num_carried_over_header_rows == 0
        assert "FirstCol" not in cont_chunk.text


def test_cascading_alternating_vmerges_trim_header_prefix_and_preserve_geometry():
    """Alternating 2-row vertical merges cascade backward cleanly to the safe header prefix."""
    doc = docx.Document()
    table = doc.add_table(rows=5, cols=2)
    for row_idx in range(4):
        _mark_row_header(table.rows[row_idx])

    table.cell(0, 0).text = "TopA"
    table.cell(0, 1).text = "TopB"
    table.cell(1, 0).merge(table.cell(2, 0)).text = "M1"
    table.cell(1, 1).text = "R1C1"
    table.cell(2, 1).merge(table.cell(3, 1)).text = "M2"
    table.cell(3, 0).merge(table.cell(4, 0)).text = "M3"
    table.cell(4, 1).text = "R4C1"

    table_el = _partition_single_table(doc, infer_table_structure=True)

    assert table_el.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>TopA</th><th>TopB</th></tr></thead>"
        "<tbody>"
        '<tr><td rowspan="2">M1</td><td>R1C1</td></tr>'
        '<tr><td rowspan="2">M2</td></tr>'
        '<tr><td rowspan="2">M3</td></tr>'
        "<tr><td>R4C1</td></tr>"
        "</tbody>"
        "</table>"
    )


class _CountingRow(Sequence[SpannedCell]):
    """Row sequence wrapper that counts cell iterations deterministically."""

    def __init__(self, cells: Sequence[SpannedCell], counter: list[int]) -> None:
        self._cells = cells
        self._counter = counter

    def __len__(self) -> int:
        return len(self._cells)

    @overload
    def __getitem__(self, index: int) -> SpannedCell: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[SpannedCell]: ...

    def __getitem__(self, index: int | slice) -> SpannedCell | Sequence[SpannedCell]:
        return self._cells[index]

    def __iter__(self) -> Iterator[SpannedCell]:
        for cell in self._cells:
            self._counter[0] += 1
            yield cell


class _CountingMatrix(Sequence[Sequence[SpannedCell]]):
    """Matrix sequence wrapper that counts row accesses and cell iterations."""

    def __init__(self, rows: Sequence[Sequence[SpannedCell]]) -> None:
        self._rows = rows
        self.row_accesses = 0
        self._cell_visits = [0]

    @property
    def cell_visits(self) -> int:
        return self._cell_visits[0]

    def __len__(self) -> int:
        return len(self._rows)

    @overload
    def __getitem__(self, index: int) -> Sequence[SpannedCell]: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[Sequence[SpannedCell]]: ...

    def __getitem__(
        self, index: int | slice
    ) -> Sequence[SpannedCell] | Sequence[Sequence[SpannedCell]]:
        if isinstance(index, slice):
            return self._rows[index]
        self.row_accesses += 1
        return _CountingRow(self._rows[index], self._cell_visits)


class _StubRow:
    """Minimal row stub carrying a real `<w:tr>` element for `_leading_header_row_count`."""

    def __init__(self, is_header: bool) -> None:
        self._tr = OxmlElement("w:tr")
        if is_header:
            tr_pr = OxmlElement("w:trPr")
            tr_pr.append(OxmlElement("w:tblHeader"))
            self._tr.append(tr_pr)


def test_leading_header_row_count_work_is_linear_under_cascading_merges():
    """Worst-case alternating 2-row vertical merges inspect each row and cell at most once."""
    n_marked_headers = 2_000
    rows: list[Any] = [_StubRow(is_header=True) for _ in range(n_marked_headers)]
    rows.append(_StubRow(is_header=False))

    # Row 0 is unmerged; rows 1..n_marked_headers-1 form a cascading chain of 2-row spans
    # where row (n_marked_headers - 1) crosses into the trailing body row.
    raw_matrix: list[list[SpannedCell]] = [[("H0", 1, 1), ("H1", 1, 1)]]
    for r in range(1, n_marked_headers):
        raw_matrix.append([(f"M{r}", 1, 2)])
    raw_matrix.append([("Tail", 1, 1)])

    counted = _CountingMatrix(raw_matrix)
    header_count = _leading_header_row_count(rows, counted)

    assert header_count == 1
    assert counted.row_accesses == n_marked_headers
    assert counted.cell_visits <= n_marked_headers + 1
