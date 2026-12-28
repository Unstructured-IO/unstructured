"""Leave out table rows that were deleted with track changes on."""

from __future__ import annotations

import io

import docx
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.table import Table as DocxTable
from docx.table import _Row

from unstructured.documents.elements import Element
from unstructured.partition.docx import partition_docx


def _add_table(document, rows: list[list[str]]) -> DocxTable:
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    for row, texts in zip(table.rows, rows):
        for cell, text in zip(row.cells, texts):
            cell.text = text
    return table


def _delete(row: _Row) -> None:
    """Mark `row` and its text as deleted, as Word does when track changes is on."""
    row._tr.get_or_add_trPr().append(
        parse_xml(f'<w:del {nsdecls("w")} w:id="1" w:author="a" w:date="2026-01-02T00:00:00Z"/>')
    )
    for r in row._tr.xpath(".//w:r"):
        for t in r.xpath("w:t"):
            t.tag = qn("w:delText")
        deletion = OxmlElement("w:del")
        r.addprevious(deletion)
        deletion.append(r)


def _partition(document) -> list[Element]:
    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    return partition_docx(file=stream, languages=["eng"])


def test_partition_docx_leaves_out_a_deleted_table_row():
    document = docx.Document()
    table = _add_table(document, [["Item", "Price"], ["Old", "10"], ["New", "12"]])
    _delete(table.rows[1])

    (element,) = _partition(document)

    assert element.text == "Item Price New 12"
    assert element.metadata.text_as_html == (
        "<table><tr><td>Item</td><td>Price</td></tr><tr><td>New</td><td>12</td></tr></table>"
    )


def test_partition_docx_leaves_out_a_table_whose_rows_were_all_deleted():
    document = docx.Document()
    document.add_paragraph("Before the table.")
    table = _add_table(document, [["Old", "10"]])
    _delete(table.rows[0])
    document.add_paragraph("After the table.")

    assert [e.text for e in _partition(document)] == ["Before the table.", "After the table."]


def test_partition_docx_leaves_out_a_deleted_row_of_a_nested_table():
    document = docx.Document()
    outer = _add_table(document, [["Outer", ""]])
    nested = outer.cell(0, 1).add_table(rows=2, cols=1)
    nested.cell(0, 0).text = "gone"
    nested.cell(1, 0).text = "kept"
    _delete(nested.rows[0])

    (element,) = _partition(document)

    assert element.metadata.text_as_html == "<table><tr><td>Outer</td><td>kept</td></tr></table>"


def test_partition_docx_keeps_the_rest_of_a_vertical_merge_that_lost_a_row():
    document = docx.Document()
    table = _add_table(document, [["Fruit", "Apple"], ["", "Pear"], ["", "Plum"]])
    table.cell(0, 0).merge(table.cell(2, 0)).text = "Fruit"
    _delete(table.rows[1])

    (element,) = _partition(document)

    assert element.metadata.text_as_html == (
        '<table><tr><td rowspan="2">Fruit</td><td>Apple</td></tr><tr><td>Plum</td></tr></table>'
    )


def test_partition_docx_does_not_join_the_rest_of_a_vertical_merge_to_the_row_above():
    document = docx.Document()
    table = _add_table(
        document, [["Kind", "Name"], ["Fruit", "Apple"], ["", "Pear"], ["", "Plum"], ["", "Fig"]]
    )
    table.cell(1, 0).merge(table.cell(4, 0)).text = "Fruit"
    # -- the row that starts the merge and the one after it --
    _delete(table.rows[1])
    _delete(table.rows[2])

    (element,) = _partition(document)

    assert element.metadata.text_as_html == (
        "<table><tr><td>Kind</td><td>Name</td></tr>"
        '<tr><td rowspan="2"/><td>Plum</td></tr><tr><td>Fig</td></tr></table>'
    )


def test_partition_docx_reads_a_table_whose_deleted_row_has_an_invalid_cell_span():
    document = docx.Document()
    table = _add_table(document, [["Fruit", "Apple"], ["", "Pear"]])
    table.cell(0, 0).merge(table.cell(1, 0)).text = "Fruit"
    table.cell(0, 1)._tc.get_or_add_tcPr().append(
        parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="many"/>')
    )
    _delete(table.rows[0])

    (element,) = _partition(document)

    assert element.text == "Pear"


def test_partition_docx_keeps_an_inserted_table_row():
    document = docx.Document()
    table = _add_table(document, [["Item"], ["New"]])
    table.rows[1]._tr.get_or_add_trPr().append(
        parse_xml(f'<w:ins {nsdecls("w")} w:id="1" w:author="a"/>')
    )

    (element,) = _partition(document)

    assert element.text == "Item New"
