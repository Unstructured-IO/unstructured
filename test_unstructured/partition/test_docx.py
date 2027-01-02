# pyright: reportPrivateUsage=false

"""Test suite for `unstructured.partition.docx` module."""

from __future__ import annotations

import hashlib
import io
import logging
import pathlib
import re
import tempfile
import threading
from collections import Counter
from typing import Any, Callable, Iterator

import docx
import pytest
from docx.document import Document
from docx.enum.section import WD_SECTION
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.parts.document import DocumentPart
from docx.section import Section
from docx.styles.style import _CharacterStyle
from docx.text.paragraph import Paragraph
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    FixtureRequest,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
    instance_mock,
    property_mock,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import (
    Address,
    CompositeElement,
    Element,
    Footer,
    Header,
    Image,
    ListItem,
    NarrativeText,
    PageBreak,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.partition.auto import partition
from unstructured.partition.docx import (
    DocxPartitionerOptions,
    _DocxPartitioner,
    _load_docx_document,
    _row_grid_width,
    partition_docx,
    register_picture_partitioner,
)
from unstructured.partition.utils.constants import (
    UNSTRUCTURED_INCLUDE_DEBUG_METADATA,
    PartitionStrategy,
)

# -- docx-file loading behaviors -----------------------------------------------------------------


def test_partition_docx_from_filename(
    mock_document_file_path: str, expected_elements: list[Element]
):
    elements = partition_docx(mock_document_file_path)

    assert elements == expected_elements
    assert elements[0].metadata.page_number is None
    for element in elements:
        assert element.metadata.filename == "mock_document.docx"
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"docx"}


def test_partition_docx_with_spooled_file(
    mock_document_file_path: str, expected_elements: list[Text]
):
    """`partition_docx()` accepts a SpooledTemporaryFile as its `file` argument.

    `python-docx` will NOT accept a `SpooledTemporaryFile` in Python versions before 3.11 so we need
    to ensure the source file is appropriately converted in this case.
    """
    with tempfile.SpooledTemporaryFile() as spooled_temp_file:
        with open(mock_document_file_path, "rb") as test_file:
            spooled_temp_file.write(test_file.read())
        spooled_temp_file.seek(0)

        elements = partition_docx(file=spooled_temp_file)

    assert elements == expected_elements
    assert all(e.metadata.filename is None for e in elements)


def test_partition_docx_from_file(mock_document_file_path: str, expected_elements: list[Text]):
    with open(mock_document_file_path, "rb") as f:
        elements = partition_docx(file=f)
    assert elements == expected_elements
    for element in elements:
        assert element.metadata.filename is None


def test_partition_docx_uses_file_path_when_both_are_specified(
    mock_document_file_path: str, expected_elements: list[Text]
):
    f = io.BytesIO(b"abcde")
    elements = partition_docx(filename=mock_document_file_path, file=f)
    assert elements == expected_elements


def test_partition_docx_raises_with_neither():
    with pytest.raises(ValueError, match="either `filename` or `file` argument must be provided"):
        partition_docx()


# ------------------------------------------------------------------------------------------------


def test_parition_docx_from_team_chat():
    """Docx with no sections partitions recognizing both paragraphs and tables."""
    elements = partition_docx(example_doc_path("teams_chat.docx"))
    assert [e.text for e in elements] == [
        "0:0:0.0 --> 0:0:1.510\nSome Body\nOK. Yeah.",
        "0:0:3.270 --> 0:0:4.250\nJames Bond\nUmm.",
        "saved-by Dennis Forsythe",
    ]
    assert [type(e) for e in elements] == [Text, Text, Table]


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_docx_infer_table_structure(infer_table_structure: bool):
    elements = partition_docx(
        example_doc_path("fake_table.docx"), infer_table_structure=infer_table_structure
    )
    table_element_has_text_as_html_field = (
        hasattr(elements[0].metadata, "text_as_html")
        and elements[0].metadata.text_as_html is not None
    )
    assert table_element_has_text_as_html_field == infer_table_structure


def test_partition_docx_processes_table():
    elements = partition_docx(example_doc_path("fake_table.docx"))

    assert isinstance(elements[0], Table)
    assert elements[0].text == ("Header Col 1 Header Col 2 Lorem ipsum A Link example")
    assert elements[0].metadata.text_as_html == (
        "<table>"
        "<tr><td>Header Col 1</td><td>Header Col 2</td></tr>"
        "<tr><td>Lorem ipsum</td><td>A Link example</td></tr>"
        "</table>"
    )
    assert elements[0].metadata.filename == "fake_table.docx"


def test_partition_docx_table_with_merged_cells_reports_spans_instead_of_duplicating_text():
    """A merged cell's text must appear in exactly one `<td>`, marked with colspan/rowspan.

    Fixture table is:

        +---+-------+
        | a | b     |
        |   +---+---+
        |   | c | d |
        +---+---+   |
        | e     |   |
        +-------+---+
    """
    elements = partition_docx(example_doc_path("docx-tables.docx"), infer_table_structure=True)
    tables = [e for e in elements if isinstance(e, Table)]
    table = next(t for t in tables if t.text == "a b c d e")

    assert table.metadata.text_as_html == (
        "<table>"
        '<tr><td rowspan="2">a</td><td colspan="2">b</td></tr>'
        '<tr><td>c</td><td rowspan="2">d</td></tr>'
        '<tr><td colspan="2">e</td></tr>'
        "</table>"
    )
    # -- no cell's text is duplicated across more than one `<td>` --
    for letter in "abcde":
        assert table.metadata.text_as_html.count(f">{letter}<") == 1


def test_partition_docx_table_with_full_width_vertical_merge_reports_a_tr_for_every_row(tmp_path):
    """A grid-row entirely covered by a `rowspan` (no originating cells of its own) still needs
    its own `<tr>` in the output. HTML `rowspan` counts actual `<tr>` elements, not "rows that
    happened to have content" -- suppressing this row would shift the column-placement of every
    row after it.

        +---+
        | A |
        |   |
        +---+
        | B |
        +---+
    """
    document = docx.Document()
    table = document.add_table(rows=3, cols=1)
    table.cell(0, 0).merge(table.cell(1, 0)).text = "A"
    table.cell(2, 0).text = "B"
    docx_path = tmp_path / "vertical-merge.docx"
    document.save(str(docx_path))

    elements = partition_docx(str(docx_path), infer_table_structure=True)
    table_element = next(e for e in elements if isinstance(e, Table))

    assert table_element.metadata.text_as_html == (
        '<table><tr><td rowspan="2">A</td></tr><tr></tr><tr><td>B</td></tr></table>'
    )


def test_partition_docx_table_with_merged_cell_in_nested_table_does_not_duplicate_its_text(
    tmp_path,
):
    """A merged cell in a table nested inside another table's cell contributes its text once.

    Nested tables are flattened to plain text rather than nested `<table>` HTML, but that
    flattening must still collapse a merged cell to a single occurrence of its text.
    """
    document = docx.Document()
    outer_table = document.add_table(rows=1, cols=1)
    nested_table = outer_table.cell(0, 0).add_table(rows=2, cols=2)
    nested_table.cell(0, 0).merge(nested_table.cell(0, 1)).text = "MERGEDNESTED"
    nested_table.cell(1, 0).text = "foo"
    nested_table.cell(1, 1).text = "bar"
    docx_path = tmp_path / "nested-merged-cell.docx"
    document.save(str(docx_path))

    elements = partition_docx(str(docx_path), infer_table_structure=True)
    table_element = next(e for e in elements if isinstance(e, Table))

    assert table_element.text == "MERGEDNESTED foo bar"
    assert table_element.metadata.text_as_html == (
        "<table><tr><td>MERGEDNESTED foo bar</td></tr></table>"
    )


def test_partition_docx_merged_cell_table_chunks_without_corrupting_rowspan_geometry(tmp_path):
    """A DOCX table with a real vertical merge, partitioned then chunked with a small window,
    must never split between rows an active `rowspan` still covers without correcting for it --
    doing so would leave a continuation `TableChunk` with cells shifted into the wrong column.
    Splitting is fine as long as the covering cell's `rowspan` is rewritten to match, and
    re-materialized in whichever fragment doesn't hold the row that originally declared it."""
    document = docx.Document()
    table = document.add_table(rows=4, cols=2)
    table.cell(0, 0).merge(table.cell(1, 0)).merge(table.cell(2, 0)).text = "REGIONWIDE TOTAL"
    table.cell(0, 1).text = "alpha bravo charlie"
    table.cell(1, 1).text = "delta echo foxtrot"
    table.cell(2, 1).text = "golf hotel india"
    table.cell(3, 0).text = "juliet"
    table.cell(3, 1).text = "kilo lima mike"
    docx_path = tmp_path / "merged-cell-chunking.docx"
    document.save(str(docx_path))

    elements = partition_docx(str(docx_path), infer_table_structure=True)
    table_element = next(e for e in elements if isinstance(e, Table))
    assert 'rowspan="3"' in table_element.metadata.text_as_html

    chunks = chunk_by_title([table_element], max_characters=60)

    assert len(chunks) == 3, "fixture should be oversized enough to actually require a split"
    assert all(isinstance(chunk, TableChunk) for chunk in chunks)
    assert all(len(chunk.text) <= 60 for chunk in chunks)
    # -- the rowspan-3 group is itself too big for the window, so it's split on a row boundary;
    # -- the covering cell's rowspan is rewritten to the rows present in the first fragment --
    assert chunks[0].metadata.text_as_html == (
        "<table>"
        '<tr><td rowspan="2">REGIONWIDE TOTAL</td><td>alpha bravo charlie</td></tr>'
        "<tr><td>delta echo foxtrot</td></tr>"
        "</table>"
    )
    # -- the covering cell is re-materialized (rowspan="1") in the next fragment, which doesn't
    # -- include the row that originally declared the span, keeping columns aligned --
    assert chunks[1].metadata.text_as_html == (
        "<table><tr><td>REGIONWIDE TOTAL</td><td>golf hotel india</td></tr></table>"
    )
    # -- the final row lands in its own chunk with both its cells correctly positioned --
    assert chunks[2].metadata.text_as_html == (
        "<table><tr><td>juliet</td><td>kilo lima mike</td></tr></table>"
    )


def test_partition_docx_grabs_header_and_footer():
    elements = partition_docx(example_doc_path("handbook-1p.docx"))

    assert elements[0] == Header("US Trustee Handbook")
    assert elements[-1] == Footer("Copyright")
    for element in elements:
        assert element.metadata.filename == "handbook-1p.docx"


# -- page-break behaviors ------------------------------------------------------------------------


def test_partition_docx_includes_neither_page_breaks_nor_numbers_when_rendered_breaks_not_present():
    """Hard page-breaks by themselves are not enough to locate page-breaks in a document.

    In particular, they are redundant when rendered page-breaks are present, which they usually are
    in a native Word document, so lead to double-counting those page-breaks. When rendered page
    breaks are *not* present, only a small fraction will be represented by hard page-breaks so hard
    breaks are a false-positive and will generally produce incorrect page numbers.
    """
    elements = partition_docx(
        example_doc_path("handbook-1p-no-rendered-page-breaks.docx"), include_page_breaks=True
    )

    assert "PageBreak" not in [type(e).__name__ for e in elements]
    assert all(e.metadata.page_number is None for e in elements)


def test_partition_docx_includes_page_numbers_when_page_break_elements_are_suppressed():
    """Page-number metadata is not supressed when `include_page_breaks` arga is False.

    Only inclusion of PageBreak elements is affected by that option.
    """
    elements = partition_docx(example_doc_path("handbook-1p.docx"), include_page_breaks=False)

    assert "PageBreak" not in [type(e).__name__ for e in elements]
    assert elements[1].metadata.page_number == 1
    assert elements[-2].metadata.page_number == 2


def test_partition_docx_includes_page_break_elements_when_so_instructed():
    elements = partition_docx(
        example_doc_path("handbook-1p.docx"), include_page_breaks=True, starting_page_number=3
    )

    assert "PageBreak" in [type(e).__name__ for e in elements]
    assert elements[1].metadata.page_number == 3
    assert elements[-2].metadata.page_number == 4


# ------------------------------------------------------------------------------------------------


def test_partition_docx_detects_lists():
    elements = partition_docx(example_doc_path("example-list-items-multiple.docx"))

    assert elements[-1] == ListItem(
        "(a) This is simply dummy text of the printing and typesetting industry.",
    )
    assert sum(1 for e in elements if isinstance(e, ListItem)) == 10


# -- auto-numbered list labels -------------------------------------------------------------------

_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _add_legacy_checkbox(paragraph, properties, instruction="FORMCHECKBOX", result=""):
    """Append the field runs Word uses for a legacy checkbox."""
    xml = (
        f'<w:p {_W_NS}><w:r><w:fldChar w:fldCharType="begin"><w:ffData>'
        f"<w:checkBox>{properties}</w:checkBox></w:ffData></w:fldChar></w:r>"
        f"<w:r><w:instrText> {instruction} </w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'{result}<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
    )
    for run in parse_xml(xml):
        paragraph._p.append(run)


def test_partition_docx_keeps_legacy_checkbox_states_inline(tmp_path):
    document = docx.Document()
    paragraph = document.add_paragraph("Approved ")
    _add_legacy_checkbox(paragraph, '<w:default w:val="0"/><w:checked/>')
    paragraph.add_run("; return required ")
    _add_legacy_checkbox(paragraph, '<w:default w:val="1"/><w:checked w:val="0"/>')
    paragraph.add_run(".")
    path = tmp_path / "form.docx"
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == "Approved ☒; return required ☐."


def test_partition_docx_uses_legacy_checkbox_defaults_in_table_text_and_html(tmp_path):
    document = docx.Document()
    table = document.add_table(rows=1, cols=2)
    for cell, default in zip(table.rows[0].cells, ("<w:default/>", "")):
        _add_legacy_checkbox(cell.paragraphs[0], default)
    path = tmp_path / "form.docx"
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == "☒ ☐"
    assert element.metadata.text_as_html == "<table><tr><td>☒</td><td>☐</td></tr></table>"


@pytest.mark.parametrize(("removed", "added"), [("del", "ins"), ("moveFrom", "moveTo")])
def test_partition_docx_reads_only_the_accepted_checkbox_result(tmp_path, removed, added):
    document = docx.Document()
    paragraph = document.add_paragraph()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    for p in (paragraph, cell.paragraphs[0]):
        p.add_run("Status ")
        _add_legacy_checkbox(
            p,
            '<w:checked w:val="0"/>',
            result=(
                f'<w:{removed} w:id="1" w:author="Editor">'
                f'<w:r><w:fldChar w:fldCharType="end"/></w:r></w:{removed}>'
                f'<w:{added} w:id="2" w:author="Editor"><w:r><w:t>☐</w:t></w:r></w:{added}>'
            ),
        )
    path = tmp_path / "reviewed-form.docx"
    document.save(path)

    body, table = partition_docx(path)

    assert body.text == table.text == "Status ☐"
    assert table.metadata.text_as_html == "<table><tr><td>Status ☐</td></tr></table>"


def test_partition_docx_keeps_cached_checkbox_text_and_ignores_other_fields(tmp_path):
    document = docx.Document()
    paragraph = document.add_paragraph("Status ")
    _add_legacy_checkbox(paragraph, "<w:checked/>", result="<w:r><w:t>☒</w:t></w:r>")
    _add_legacy_checkbox(paragraph, "<w:checked/>", instruction="FORMTEXT")
    paragraph.add_run(".")
    path = tmp_path / "form.docx"
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == "Status ☒."


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ('<w:result w:val="2"/>', "Ship to Peru."),
        ('<w:result w:val="0"/><w:default w:val="1"/>', "Ship to Canada."),
        ('<w:default w:val="1"/>', "Ship to India."),
        # -- without a selection the first item is shown --
        ("", "Ship to Canada."),
        # -- a selection that is not in the list is ignored --
        ('<w:result w:val="3"/><w:default w:val="1"/>', "Ship to India."),
        pytest.param(
            f'<w:result w:val="{"9" * 5000}"/><w:default w:val="1"/>',
            "Ship to India.",
            id="thousands-of-digits",
        ),
        ('<w:result w:val="-1"/>', "Ship to Canada."),
    ],
)
def test_partition_docx_keeps_the_selected_item_of_a_legacy_drop_down_list(
    tmp_path, selection: str, expected: str
):
    items = "".join(f'<w:listEntry w:val="{item}"/>' for item in ("Canada", "India", "Peru"))
    field = (
        f'<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:ddList>{selection}{items}</w:ddList>'
        "</w:ffData></w:fldChar></w:r>"
        '<w:r><w:instrText xml:space="preserve"> FORMDROPDOWN </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>{result}'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )
    path = _docx_with_body_xml(
        tmp_path,
        _p(_r("Ship to ") + field.format(result="") + _r(".")),
        # -- the text of a field that has a result is not repeated --
        _p(_r("Bill to ") + field.format(result=_r("Chile")) + _r(".")),
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [expected, "Bill to Chile."]


_SEQ_COMPLEX = (
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
    '<w:r><w:instrText xml:space="preserve"> SEQ Table \\* ARABIC </w:instrText></w:r>'
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    "<w:r><w:t>2</w:t></w:r>"
    '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
)
_SEQ_SIMPLE = '<w:fldSimple w:instr=" SEQ Table \\* ARABIC "><w:r><w:t>2</w:t></w:r></w:fldSimple>'


@pytest.mark.parametrize(
    "wrapped",
    [
        _SEQ_SIMPLE,
        _SEQ_COMPLEX,
        f'<w:ins w:id="1" w:author="a">{_SEQ_SIMPLE}</w:ins>',
        f'<w:ins w:id="1" w:author="a">{_SEQ_COMPLEX}</w:ins>',
        f'<w:smartTag w:uri="u" w:element="e">{_SEQ_COMPLEX}</w:smartTag>',
        f"<w:sdt><w:sdtContent>{_SEQ_COMPLEX}</w:sdtContent></w:sdt>",
        f'<w:hyperlink w:anchor="t2">{_SEQ_SIMPLE}</w:hyperlink>',
    ],
)
def test_partition_docx_keeps_the_number_of_a_caption_field_however_it_is_wrapped(
    tmp_path, wrapped: str
):
    path = str(tmp_path / "caption.docx")
    document = docx.Document()
    paragraph = document.add_paragraph()
    for child in parse_xml(
        f'<w:p {_W_NS}><w:r><w:t xml:space="preserve">Table </w:t></w:r>{wrapped}'
        "<w:r><w:t>: Puppy Naps</w:t></w:r></w:p>"
    ):
        paragraph._p.append(child)
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == "Table 2: Puppy Naps"


def test_partition_docx_separates_text_box_text_from_its_anchor_runs(tmp_path):
    path = str(tmp_path / "text_box.docx")
    document = docx.Document()
    paragraph = document.add_paragraph("Fetch ")
    paragraph._p.append(
        parse_xml(
            f"<w:r {_W_NS}><w:pict><w:txbxContent><w:p><w:r><w:t>squirrel</w:t></w:r></w:p>"
            "</w:txbxContent></w:pict></w:r>"
        )
    )
    paragraph.add_run("stick")
    document.save(path)

    assert [element.text for element in partition_docx(path)] == ["Fetch stick", "squirrel"]


def _docx_with_body_xml(tmp_path, *body_xml: str) -> str:
    path = str(tmp_path / "nested.docx")
    document = docx.Document()
    for xml in body_xml:
        document.element.body.insert(len(document.element.body) - 1, parse_xml(xml))
    document.save(path)
    return path


def _p(inner: str) -> str:
    return f"<w:p {_W_NS}>{inner}</w:p>"


def _r(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _paged_p(text: str) -> str:
    """`w:p` with one run containing `text`, where each "|" is a rendered page-break."""
    content = "<w:lastRenderedPageBreak/>".join(
        f"<w:t>{t}</w:t>" * bool(t) for t in text.split("|")
    )
    return _p(f"<w:r>{content}</w:r>")


def _paged_table(*rows: list[str]) -> str:
    """`w:tbl` with a cell for each item in `rows`, either cell text or the XML of its content."""
    trs = (
        "".join(f"<w:tc>{c if c.startswith('<') else _paged_p(c)}</w:tc>" for c in row)
        for row in rows
    )
    return f"<w:tbl {_W_NS}>{''.join(f'<w:tr>{tr}</w:tr>' for tr in trs)}</w:tbl>"


_FIELD_START = (
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
    "<w:r><w:instrText> REF t1 </w:instrText></w:r>"
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
)


# -- the page-breaks follow the pattern Word writes, see `_table_page_breaks()` --
@pytest.mark.parametrize(
    ("body_xml", "expected"),
    [
        pytest.param(
            [_paged_table(["a", "b"], ["|c", "d"], ["e", "f"], ["|g", "h"]), _paged_p("After.")],
            [("a b c d e f g h", 1), ("", None), ("", None), ("After.", 3)],
            id="rows-that-start-a-page",
        ),
        pytest.param(
            [_paged_table(["|a", "b"]), _paged_p("After.")],
            [("", None), ("a b", 2), ("After.", 2)],
            id="table-that-starts-a-page",
        ),
        pytest.param(
            [_paged_table(["a|a", "|b|b", "|c"], ["|d", "e", "f"]), _paged_p("After.")],
            [("aa bb c d e f", 1), ("", None), ("After.", 2)],
            id="row-split-across-pages",
        ),
        pytest.param(
            [_paged_table(["a", "b|b|b"]), _paged_p("|After."), _paged_p("|Next.")],
            [("a bbb", 1), ("", None), ("", None), ("After.", 3), ("", None), ("Next.", 4)],
            id="last-row-split-across-pages",
        ),
        pytest.param(
            [_paged_table(["a", "b|b"]), _p(""), _paged_p("|After.")],
            [("a bb", 1), ("", None), ("", None), ("After.", 3)],
            id="empty-paragraph-after-a-split-row",
        ),
        pytest.param(
            [
                _paged_table(["a", "b|b"]),
                _p("<w:r/><w:r><w:lastRenderedPageBreak/><w:t>After.</w:t></w:r>"),
                _paged_p("Next."),
            ],
            [("a bb", 1), ("", None), ("After.", 2), ("Next.", 2)],
            id="empty-run-before-the-break-after-a-split-row",
        ),
        pytest.param(
            [
                _paged_table(["a", "b|b"]),
                _p(
                    '<w:hyperlink w:anchor="x"><w:r><w:lastRenderedPageBreak/><w:t>After.</w:t>'
                    "</w:r></w:hyperlink>"
                ),
                _paged_p("Next."),
            ],
            [("a bb", 1), ("", None), ("After.", 2), ("Next.", 2)],
            id="hyperlink-starting-with-the-break-after-a-split-row",
        ),
        pytest.param(
            [
                _paged_table(["a", "b|b"]),
                _p(f"{_FIELD_START}<w:r><w:lastRenderedPageBreak/><w:t>Table 1</w:t></w:r>"),
                _paged_p("Next."),
            ],
            [("a bb", 1), ("", None), ("Table 1", 2), ("Next.", 2)],
            id="field-starting-with-the-break-after-a-split-row",
        ),
        pytest.param(
            [
                _paged_table(
                    ["a", "b|b"],
                    [_p(f"{_FIELD_START}<w:r><w:lastRenderedPageBreak/><w:t>c</w:t></w:r>"), "d"],
                ),
                _paged_p("After."),
            ],
            [("a bb c d", 1), ("", None), ("After.", 2)],
            id="cell-field-starting-with-the-break-after-a-split-row",
        ),
        pytest.param(
            [_paged_table(["a", "b|b"]), _paged_p("|Af|ter."), _paged_p("Next.")],
            [("a bb", 1), ("", None), ("Af", 2), ("", None), ("ter.", 3), ("Next.", 3)],
            id="second-break-in-the-paragraph-after-a-split-row",
        ),
        pytest.param(
            [
                _paged_table(
                    ["a", _paged_p("b") + _paged_table(["c"], ["|d"]) + _p("")],
                    ["|e", _paged_table(["f"], ["|g|g"]) + _paged_p("|h")],
                ),
                _paged_p("|After."),
            ],
            [("a b c d e f gg h", 1), *[("", None)] * 3, ("After.", 4)],
            id="nested-tables",
        ),
    ],
)
def test_partition_docx_counts_the_pages_a_table_goes_on_for(
    tmp_path: pathlib.Path, body_xml: list[str], expected: list[tuple[str, int | None]]
):
    elements = partition_docx(_docx_with_body_xml(tmp_path, *body_xml))

    assert [(e.text, e.metadata.page_number) for e in elements] == expected


_BREAK = '<w:r><w:br w:type="%s"/></w:r>'
_RENDERED_BREAK = "<w:r><w:lastRenderedPageBreak/></w:r>"


def _link(runs: str) -> str:
    return f"<w:hyperlink>{runs}</w:hyperlink>"


@pytest.mark.parametrize(
    ("body_xml", "expected"),
    [
        (
            f"<w:sdt {_W_NS}><w:sdtContent>{_p(_r('puppy in a box'))}</w:sdtContent></w:sdt>",
            "puppy in a box",
        ),
        (
            f'<w:customXml {_W_NS} w:element="e">{_p(_r("puppy in custom xml"))}</w:customXml>',
            "puppy in custom xml",
        ),
        (
            _p(f'{_r("wag")}<w:ins w:id="1" w:author="x">{_r("wiggle")}</w:ins>{_r("woof")}'),
            "wagwigglewoof",
        ),
        (
            _p(
                f'{_r("wag")}<w:moveTo w:id="1" w:author="x">{_r("wiggle")}</w:moveTo>'
                f'<w:moveFrom w:id="2" w:author="x"><w:r><w:delText>wiggle</w:delText></w:r>'
                f"</w:moveFrom>{_r('woof')}"
            ),
            "wagwigglewoof",
        ),
        (
            _p(f'{_r("wag")}<w:smartTag w:uri="u" w:element="e">{_r("wiggle")}</w:smartTag>'),
            "wagwiggle",
        ),
        (
            _p(
                f'{_r("wag")}<w:customXml w:element="e"><w:customXmlPr/>'
                f"{_r('wiggle')}</w:customXml>"
            ),
            "wagwiggle",
        ),
        (_p(f'{_r("wag")}<w:bdo w:val="ltr">{_r("wiggle")}</w:bdo>{_r("woof")}'), "wagwigglewoof"),
    ],
)
def test_partition_docx_reads_content_wrapped_in_elements_python_docx_skips(
    tmp_path, body_xml: str, expected: str
):
    (element,) = partition_docx(_docx_with_body_xml(tmp_path, body_xml))

    assert element.text == expected


def test_partition_docx_leaves_out_deleted_text_including_a_deleted_tab_or_line_break(tmp_path):
    path = _docx_with_body_xml(
        tmp_path,
        _p(
            f'{_r("wag")}<w:del w:id="1" w:author="x"><w:r><w:tab/><w:br/>'
            f"<w:delText>chewed slipper</w:delText></w:r></w:del>{_r('wiggle')}"
        ),
    )

    (element,) = partition_docx(path)

    assert element.text == "wagwiggle"


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        (_r("wag") + _BREAK % "page" + _r("wiggle"), ["wag\nwiggle"]),
        (_r("wag") + _BREAK % "column" + _r("wiggle"), ["wag\nwiggle"]),
        (_r("wag") + _BREAK % "page" * 2 + _r("wiggle"), ["wag\nwiggle"]),
        # -- a link is not split at the rendered page-break in it, the page starts after the link --
        (_link(_r("wag") + _BREAK % "page" + _RENDERED_BREAK + _r("wiggle")), ["wag\nwiggle", ""]),
        # -- the words are apart already --
        (_BREAK % "page" + _r("wag"), ["wag"]),
        (_r("wag") + _BREAK % "page", ["wag"]),
        (_r("wag") + _BREAK % "page" + _r(" wiggle"), ["wag wiggle"]),
        (_r("wag") + "<w:r><w:tab/></w:r>" + _BREAK % "page" + _r("wiggle"), ["wag\twiggle"]),
        (_r("wag") + "<w:r><w:br/></w:r>" + _BREAK % "page" + _r("wiggle"), ["wag\nwiggle"]),
        (_r("wag") + _BREAK % "page" + _RENDERED_BREAK + _r("wiggle"), ["wag", "", "wiggle"]),
        (
            _link(_r("wag") + _RENDERED_BREAK + _r("woof")) + _BREAK % "page" + _r("wiggle"),
            ["wagwoof", "", "wiggle"],
        ),
    ],
)
def test_partition_docx_reads_a_page_or_column_break_that_joins_two_words_as_a_newline(
    tmp_path, runs: str, expected: list[str]
):
    elements = partition_docx(_docx_with_body_xml(tmp_path, _p(runs)))

    assert [e.text for e in elements] == expected


@pytest.mark.parametrize(
    ("before", "shape_runs", "after", "expected"),
    [
        (_r("wag"), _r("box"), _BREAK % "page" + _r("wiggle"), "wagbox\nwiggle"),
        (_r("wag") + _BREAK % "page", _r("box"), _r("wiggle"), "wag\nboxwiggle"),
        (_r("wag "), _r("box"), _BREAK % "page" + _r("wiggle"), "wag box\nwiggle"),
        (_r("wag") + _BREAK % "page", _r("box"), _r(" wiggle"), "wag\nbox wiggle"),
        (_r("wag"), _BREAK % "column" + _r("box"), "", "wag\nbox"),
        # -- the words are apart already --
        (_r("wag"), _r("box "), _BREAK % "page" + _r("wiggle"), "wagbox wiggle"),
        (_r("wag") + _BREAK % "page", _r(" box"), _r("wiggle"), "wag boxwiggle"),
        # -- the paragraph is not split at a rendered page-break in the shape --
        (_r("wag"), _RENDERED_BREAK, _BREAK % "page" + _r("wiggle"), "wag\nwiggle"),
    ],
)
def test_partition_docx_includes_the_text_of_an_inline_shape_when_a_break_joins_two_words(
    tmp_path, before: str, shape_runs: str, after: str, expected: str
):
    shape_xml = _drawingml_text_box_xml(f"<w:p>{shape_runs}</w:p>", placement="inline")
    paragraph_xml = f"<w:p {_SHAPE_NS}>{before}<w:r>{shape_xml}</w:r>{after}</w:p>"

    [element] = partition_docx(_docx_with_body_xml(tmp_path, paragraph_xml))

    assert element.text == expected


@pytest.mark.parametrize("break_type", ["page", "column"])
@pytest.mark.parametrize(
    ("before", "holder_run", "after", "expected"),
    [
        # -- the break is after the shape --
        ("wag", "{box }{break}", "wiggle", "wagbox wiggle"),
        ("wag ", "{box}{break}", "wiggle", "wag box\nwiggle"),
        ("wag", "{box}{break}", "wiggle", "wagbox\nwiggle"),
        ("wag", "{box}{break}", " wiggle", "wagbox wiggle"),
        ("", "{box}{break}<w:t>wiggle</w:t>", "", "box\nwiggle"),
        ("", "<w:t>wag</w:t>{box }{break}", "wiggle", "wagbox wiggle"),
        # -- the break is before the shape --
        ("wag", "{break}{box}", "wiggle", "wag\nboxwiggle"),
        ("wag", "{break}{ box}", "wiggle", "wag boxwiggle"),
        ("wag ", "{break}{box}", "wiggle", "wag boxwiggle"),
        # -- the page of a rendered page-break starts after the shape --
        ("wag", "{box}{break}<w:lastRenderedPageBreak/>", "wiggle", ["wagbox", "", "wiggle"]),
    ],
)
def test_partition_docx_reads_a_break_in_the_run_of_an_inline_shape_in_its_place(
    tmp_path, break_type: str, before: str, holder_run: str, after: str, expected: str | list[str]
):
    run = holder_run.replace("{break}", f'<w:br w:type="{break_type}"/>')
    for text in ("box ", " box", "box"):
        shape_xml = _drawingml_text_box_xml(f"<w:p>{_r(text)}</w:p>", placement="inline")
        run = run.replace("{%s}" % text, shape_xml)
    paragraph_xml = f"<w:p {_SHAPE_NS}>{_r(before)}<w:r>{run}</w:r>{_r(after)}</w:p>"

    elements = partition_docx(_docx_with_body_xml(tmp_path, paragraph_xml))

    assert [e.text for e in elements] == ([expected] if isinstance(expected, str) else expected)


@pytest.mark.parametrize("break_type", ["page", "column"])
@pytest.mark.parametrize("in_table", [True, False])
@pytest.mark.parametrize(
    ("before", "inner_text", "after", "expected"),
    [
        # -- apart in the text of the body paragraph, but not without the inner shape --
        ("wag", "box ", "wiggle", "wagbox wiggle"),
        # -- apart without the inner shape, but not in the text of the body paragraph --
        ("wag ", "box", "wiggle", "wag box\nwiggle"),
    ],
)
def test_partition_docx_reads_a_break_in_nested_inline_shapes_as_part_of_the_body_paragraph(
    tmp_path,
    break_type: str,
    in_table: bool,
    before: str,
    inner_text: str,
    after: str,
    expected: str,
):
    inner_shape = _drawingml_text_box_xml(f"<w:p>{_r(inner_text)}</w:p>", placement="inline")
    paragraph = (
        f"<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{before}</w:t></w:r><w:r>{inner_shape}</w:r>"
        f"{_BREAK % break_type}{_r(after)}</w:p>"
    )
    outer_shape = _drawingml_text_box_xml(
        _table_xml(paragraph) if in_table else paragraph, placement="inline"
    )
    path = _docx_with_body_xml(
        tmp_path,
        f"<w:p {_SHAPE_NS}><w:r>{outer_shape}</w:r>{_RENDERED_BREAK}{_r('good dog')}</w:p>",
    )

    elements = partition_docx(path)

    if in_table:
        expected_table = "wag box wiggle" if before == "wag" else "wag box\nwiggle"
        assert isinstance(elements[0], Table)
        assert [e.text for e in elements] == [expected_table, "", "good dog"]
        assert [e.metadata.page_number for e in elements if e.text] == [1, 2]
        assert elements[0].metadata.emphasized_text_contents == ["wag"]
    else:
        assert [e.text for e in elements] == [expected, "", "good dog"]
        assert [e.metadata.page_number for e in elements if e.text] == [1, 2]
        assert elements[0].metadata.emphasized_text_contents == ["wag"]


def test_partition_docx_reads_the_text_of_an_inline_shape_between_the_text_around_it(tmp_path):
    shape_xml = _drawingml_text_box_xml(f"<w:p>{_r('woof ')}</w:p>", placement="inline")
    run = f'<w:r><w:t xml:space="preserve">wag </w:t>{shape_xml}<w:t>wiggle</w:t></w:r>'

    [element] = partition_docx(_docx_with_body_xml(tmp_path, f"<w:p {_SHAPE_NS}>{run}</w:p>"))

    assert element.text == "wag woof wiggle"


@pytest.mark.parametrize("tag", ["b", "i"])
@pytest.mark.parametrize(
    ("holder_is_formatted", "shape_run_properties", "expected"),
    [
        (True, "", [("wag", "{tag}"), ("wiggle", "{tag}")]),
        (True, "<w:b/>", [("wag", "{tag}"), ("box", "b"), ("wiggle", "{tag}")]),
        (True, "<w:i/>", [("wag", "{tag}"), ("box", "i"), ("wiggle", "{tag}")]),
        (False, "<w:b/><w:i/>", [("box", "b"), ("box", "i")]),
        # -- formatting of a shape that cannot be read is left out --
        (True, '<w:b w:val="bad"/>', [("wag", "{tag}"), ("wiggle", "{tag}")]),
    ],
)
def test_partition_docx_reports_emphasis_on_each_side_of_an_inline_shape(
    tmp_path,
    tag: str,
    holder_is_formatted: bool,
    shape_run_properties: str,
    expected: list[tuple[str, str]],
):
    shape_xml = _drawingml_text_box_xml(
        f"<w:p><w:r><w:rPr>{shape_run_properties}</w:rPr><w:t>box</w:t></w:r></w:p>", "inline"
    )
    properties = f"<w:rPr><w:{tag}/></w:rPr>" if holder_is_formatted else ""
    run = f"<w:r>{properties}<w:t>wag</w:t>{shape_xml}<w:t>wiggle</w:t></w:r>"

    [element] = partition_docx(_docx_with_body_xml(tmp_path, f"<w:p {_SHAPE_NS}>{run}</w:p>"))

    assert element.text == "wagboxwiggle"
    assert element.metadata.emphasized_text_contents == [text for text, _ in expected]
    assert element.metadata.emphasized_text_tags == [t.format(tag=tag) for _, t in expected]


def test_partition_docx_reports_emphasis_on_each_side_of_an_inline_shape_in_a_table_cell(tmp_path):
    shape_xml = _drawingml_text_box_xml(f"<w:p>{_r('box')}</w:p>", placement="inline")
    run = f"<w:r><w:rPr><w:b/></w:rPr><w:t>wag</w:t>{shape_xml}<w:t>wiggle</w:t></w:r>"
    path = _docx_with_body_xml(
        tmp_path,
        f"<w:tbl {_SHAPE_NS}><w:tblGrid/><w:tr><w:tc><w:p>{run}</w:p></w:tc></w:tr></w:tbl>",
    )

    table = partition_docx(path)[0]

    assert table.text == "wag box wiggle"
    assert table.metadata.emphasized_text_contents == ["wag", "wiggle"]


def test_partition_docx_reads_a_document_with_a_page_break_outside_a_paragraph(tmp_path):
    body_xml = f'<w:ins {_W_NS} w:id="1" w:author="x">{_BREAK % "page"}</w:ins>'

    assert partition_docx(_docx_with_body_xml(tmp_path, body_xml)) == []


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        (_r("wag") + _BREAK % "page" + _RENDERED_BREAK + _r("wiggle"), "wag\nwiggle"),
        (
            _link(_r("wag") + _RENDERED_BREAK + _r("woof")) + _BREAK % "page" + _r("wiggle"),
            "wagwoof\nwiggle",
        ),
    ],
)
def test_partition_docx_keeps_words_apart_at_a_rendered_page_break_in_a_table_cell(
    tmp_path, runs: str, expected: str
):
    path = _docx_with_body_xml(
        tmp_path, f"<w:tbl {_W_NS}><w:tblGrid/><w:tr><w:tc>{_p(runs)}</w:tc></w:tr></w:tbl>"
    )

    table = partition_docx(path)[0]

    assert table.text == expected


@pytest.mark.parametrize(
    ("box_text", "expected_text"),
    [
        ("box", "wag box\nwiggle"),
        # -- the words are apart already --
        ("box ", "wag box wiggle"),
        ("", "wag\nwiggle"),
    ],
)
def test_partition_docx_includes_the_text_of_an_inline_shape_before_a_break_in_a_table_cell(
    box_text: str, expected_text: str, tmp_path: pathlib.Path
):
    shape_xml = _drawingml_text_box_xml(f"<w:p>{_r(box_text)}</w:p>", placement="inline")
    runs = f"{_r('wag')}<w:r>{shape_xml}</w:r>{_BREAK % 'page'}{_r('wiggle')}"
    path = _docx_with_body_xml(
        tmp_path,
        f"<w:tbl {_SHAPE_NS}><w:tblGrid/><w:tr><w:tc><w:p>{runs}</w:p></w:tc></w:tr></w:tbl>",
    )

    assert partition_docx(path)[0].text == expected_text


@pytest.mark.parametrize("break_type", ["page", "column"])
def test_partition_docx_keeps_words_apart_at_a_break_in_a_header_a_footer_and_a_floating_text_box(
    tmp_path, break_type: str
):
    break_ = _BREAK % break_type
    document = docx.Document()
    section = document.sections[0]
    for part, runs in (
        (section.header, _r("wag") + break_ + _r("wiggle")),
        (section.footer, _r("sit") + break_ + _r("stay")),
    ):
        part.paragraphs[0]._p.getparent().append(parse_xml(f"<w:p {_W_NS}>{runs}</w:p>"))
    _add_shape_run(
        document.add_paragraph("Good dog"),
        _text_box_xml(f"<w:p>{_r('woof')}{break_}{_r('zoomies')}</w:p>"),
    )
    path = str(tmp_path / "breaks.docx")
    document.save(path)

    texts = [e.text for e in partition_docx(path) if e.text]

    assert texts == ["wag\nwiggle", "Good dog", "woof\nzoomies", "sit\nstay"]


def test_partition_docx_leaves_out_a_content_control_that_only_shows_its_placeholder(tmp_path):
    path = _docx_with_body_xml(
        tmp_path,
        _p(
            f"{_r('Puppy name: ')}<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>"
            f"{_r('Type a puppy name here')}</w:sdtContent></w:sdt>"
        ),
    )

    (element,) = partition_docx(path)

    assert element.text == "Puppy name: "


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("<w:showingPlcHdr/>", "Puppy name: "),
        ('<w:showingPlcHdr w:val="1"/>', "Puppy name: "),
        ('<w:showingPlcHdr w:val="true"/>', "Puppy name: "),
        ('<w:showingPlcHdr w:val="on"/>', "Puppy name: "),
        ('<w:showingPlcHdr w:val="0"/>', "Puppy name: Rex"),
        ('<w:showingPlcHdr w:val="false"/>', "Puppy name: Rex"),
        ('<w:showingPlcHdr w:val="off"/>', "Puppy name: Rex"),
    ],
)
def test_partition_docx_drops_a_content_control_only_when_its_placeholder_flag_is_on(
    tmp_path, flag: str, expected: str
):
    path = _docx_with_body_xml(
        tmp_path,
        _p(
            f"{_r('Puppy name: ')}<w:sdt><w:sdtPr>{flag}</w:sdtPr><w:sdtContent>{_r('Rex')}"
            "</w:sdtContent></w:sdt>"
        ),
    )

    (element,) = partition_docx(path)

    assert element.text == expected


def test_partition_docx_leaves_the_automatic_table_of_contents_unread(tmp_path):
    toc = (
        f'<w:sdt {_W_NS}><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/>'
        f"</w:docPartObj></w:sdtPr><w:sdtContent>{_p(_r('1. Treats ..... 3'))}</w:sdtContent>"
        "</w:sdt>"
    )
    path = _docx_with_body_xml(tmp_path, toc, _p(_r("Good dog")))

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Good dog"]


def test_partition_docx_reads_a_table_whose_row_and_cell_are_wrapped_in_content_controls(
    tmp_path,
):
    cell = f"<w:sdt><w:sdtContent><w:tc>{_p(_r('Fido'))}</w:tc></w:sdtContent></w:sdt>"
    row = f"<w:tr><w:tc>{_p(_r('Rex'))}</w:tc>{cell}</w:tr>"
    path = _docx_with_body_xml(
        tmp_path,
        f"<w:tbl {_W_NS}><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>"
        f"<w:sdt><w:sdtContent>{row}</w:sdtContent></w:sdt></w:tbl>",
    )

    (table,) = partition_docx(path)

    assert isinstance(table, Table)
    assert table.text == "Rex Fido"
    assert "<td>Fido</td>" in (table.metadata.text_as_html or "")


def test_partition_docx_reads_a_content_control_in_a_header_and_a_footer(tmp_path):
    path = str(tmp_path / "hf.docx")
    document = docx.Document()
    document.add_paragraph("Good dog")
    section = document.sections[0]
    for part, text in ((section.header, "zoomies"), (section.footer, "treats")):
        paragraph = part.paragraphs[0]
        paragraph._p.append(
            parse_xml(
                f"<w:sdt {_W_NS}><w:sdtContent><w:r><w:t>{text}</w:t></w:r></w:sdtContent></w:sdt>"
            )
        )
    document.save(path)

    texts = [e.text for e in partition_docx(path)]

    assert "zoomies" in texts
    assert "treats" in texts


def _lvl_xml(ilvl: int, fmt: str, text: str, start: int = 1) -> str:
    return (
        f'<w:lvl w:ilvl="{ilvl}"><w:start w:val="{start}"/><w:numFmt w:val="{fmt}"/>'
        f'<w:lvlText w:val="{text}"/></w:lvl>'
    )


def _numbered_docx(
    tmp_path: pathlib.Path,
    paragraphs: list[tuple[str, int | None, int]],
    *,
    numbering_xml: str | None = None,
) -> str:
    """Path of a DOCX whose numbering definitions are those in `numbering_xml`.

    Each item of `paragraphs` is `(text, num_id, ilvl)`; `num_id=None` makes a plain paragraph.
    Numbering definitions available by default:

    - numId 1: multilevel list, levels `%1.` decimal, `%2)` lowerLetter, `%3.` lowerRoman
    - numId 2: bullet list
    - numId 3: same abstract definition as numId 1 but level 0 restarts at 5
    - numId 4: same abstract definition as numId 1 with no override
    - style "NumberedStyle" is bound to numId 1 and "ChildStyle" is based on it
    - style "LinkedStyle" is bound to numId 1 at ilvl 0
    - style "OutlinedStyle" is bound to numId 1 and has outline level 0, "OutlinedChildStyle" is
      based on "OutlinedStyle", "OutlinedGrandchildStyle" is based on "OutlinedChildStyle",
      "BodyOverChildStyle" is based on "OutlinedStyle" with outline level 9, and
      "BodyOutlineStyle" is bound to numId 1 with outline level 9
    """
    numbering_xml = numbering_xml or (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0">'
        + _lvl_xml(0, "decimal", "%1.")
        + _lvl_xml(1, "lowerLetter", "%2)")
        + _lvl_xml(2, "lowerRoman", "%3.")
        + "</w:abstractNum>"
        '<w:abstractNum w:abstractNumId="1">' + _lvl_xml(0, "bullet", "•") + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
        '<w:num w:numId="3"><w:abstractNumId w:val="0"/>'
        '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride></w:num>'
        '<w:num w:numId="4"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    document = docx.Document()
    numbering = document.part.numbering_part.element
    for child in list(numbering):
        numbering.remove(child)
    for child in parse_xml(numbering_xml):
        numbering.append(child)
    styles = document.styles.element
    styles.append(
        parse_xml(
            f'<w:style {_W_NS} w:type="paragraph" w:styleId="NumberedStyle">'
            '<w:name w:val="NumberedStyle"/><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr>'
            "</w:style>"
        )
    )
    styles.append(
        parse_xml(
            f'<w:style {_W_NS} w:type="paragraph" w:styleId="ChildStyle">'
            '<w:name w:val="ChildStyle"/><w:basedOn w:val="NumberedStyle"/></w:style>'
        )
    )
    styles.append(
        parse_xml(
            f'<w:style {_W_NS} w:type="paragraph" w:styleId="LinkedStyle">'
            '<w:name w:val="LinkedStyle"/><w:pPr><w:numPr><w:ilvl w:val="0"/>'
            '<w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
        )
    )
    for style_id, based_on, outline in [
        ("OutlinedStyle", None, 0),
        ("OutlinedChildStyle", "OutlinedStyle", None),
        ("OutlinedGrandchildStyle", "OutlinedChildStyle", None),
        ("BodyOverChildStyle", "OutlinedStyle", 9),
        ("BodyOutlineStyle", None, 9),
    ]:
        styles.append(
            parse_xml(
                f'<w:style {_W_NS} w:type="paragraph" w:styleId="{style_id}">'
                f'<w:name w:val="{style_id}"/>'
                + (f'<w:basedOn w:val="{based_on}"/>' if based_on else "")
                + "<w:pPr>"
                + ('<w:numPr><w:numId w:val="1"/></w:numPr>' if based_on is None else "")
                + (f'<w:outlineLvl w:val="{outline}"/>' if outline is not None else "")
                + "</w:pPr></w:style>"
            )
        )
    for text, num_id, ilvl in paragraphs:
        paragraph = document.add_paragraph(text)
        if num_id is not None:
            paragraph._p.get_or_add_pPr().append(
                parse_xml(
                    f'<w:numPr {_W_NS}><w:ilvl w:val="{ilvl}"/>'
                    f'<w:numId w:val="{num_id}"/></w:numPr>'
                )
            )
    path = tmp_path / "numbered.docx"
    document.save(str(path))
    return str(path)


def test_partition_docx_prefixes_list_items_with_their_auto_numbered_labels(tmp_path):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0), ("beta", 1, 0), ("gamma", 1, 0)])

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (ListItem, "1. alpha"),
        (ListItem, "2. beta"),
        (ListItem, "3. gamma"),
    ]


def test_partition_docx_labels_nested_list_levels_and_restarts_deeper_levels(tmp_path):
    path = _numbered_docx(
        tmp_path,
        [
            ("top", 1, 0),
            ("sub one", 1, 1),
            ("sub two", 1, 1),
            ("subsub", 1, 2),
            ("top two", 1, 0),
            ("sub again", 1, 1),
        ],
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        "1. top",
        "a) sub one",
        "b) sub two",
        "i. subsub",
        "2. top two",
        "a) sub again",
    ]
    assert [e.metadata.category_depth for e in elements] == [0, 1, 1, 2, 0, 1]


def test_partition_docx_continues_counting_after_an_intervening_paragraph(tmp_path):
    path = _numbered_docx(
        tmp_path,
        [("one", 1, 0), ("two", 1, 0), ("Some narrative text between the items.", None, 0)]
        + [("three", 1, 0)],
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        "1. one",
        "2. two",
        "Some narrative text between the items.",
        "3. three",
    ]


def test_partition_docx_starts_a_restarted_list_at_its_start_override(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("b", 1, 0), ("c", 3, 0), ("d", 3, 0)])

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. b", "5. c", "6. d"]


def test_partition_docx_labels_list_items_that_inherit_numbering_from_their_style(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    for text, style in [("styled", "NumberedStyle"), ("inherited", "ChildStyle")]:
        document.add_paragraph(text, style=style)
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (ListItem, "1. styled"),
        (ListItem, "2. inherited"),
    ]


def test_partition_docx_looks_up_each_paragraph_style_once(tmp_path, mocker: MockFixture):
    document = docx.Document()
    for i in range(20):
        document.add_paragraph(f"Paragraph {i} uses the default style.")
        document.add_paragraph(f"Heading {i}", style="Heading 1")
        document.add_paragraph(f"Item {i}", style="List Bullet")
    path = str(tmp_path / "styles.docx")
    document.save(path)
    get_style = mocker.spy(DocumentPart, "get_style")

    elements = partition_docx(path)

    assert len(elements) == 60
    # -- three style-ids, each looked up by the partitioner and by the list-label renderer,
    # -- however many paragraphs use them --
    assert get_style.call_count == 6


def test_partition_docx_does_not_prefix_bulleted_list_items(tmp_path):
    path = _numbered_docx(tmp_path, [("first", 2, 0), ("second", 2, 0)])

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "first"), (ListItem, "second")]


def test_partition_docx_leaves_typed_in_numbers_unchanged(tmp_path):
    path = _numbered_docx(tmp_path, [("1. alpha", None, 0), ("2. beta", None, 0)])

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. alpha", "2. beta"]


@pytest.mark.parametrize(
    ("num_fmt", "expected_labels"),
    [
        ("decimal", ["1.", "2.", "3.", "4."]),
        ("lowerLetter", ["a.", "b.", "c.", "d."]),
        ("upperLetter", ["A.", "B.", "C.", "D."]),
        ("lowerRoman", ["i.", "ii.", "iii.", "iv."]),
        ("upperRoman", ["I.", "II.", "III.", "IV."]),
    ],
)
def test_partition_docx_formats_labels_by_number_format(
    tmp_path, num_fmt: str, expected_labels: list[str]
):
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0">' + _lvl_xml(0, num_fmt, "%1.") + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(
        tmp_path, [(f"item {n}", 1, 0) for n in range(4)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        f"{label} item {n}" for n, label in enumerate(expected_labels)
    ]


def test_partition_docx_wraps_letter_labels_past_z(tmp_path):
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0">'
        + _lvl_xml(0, "lowerLetter", "%1.", start=26)
        + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(tmp_path, [("x", 1, 0), ("y", 1, 0)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["z. x", "aa. y"]


@pytest.mark.parametrize(
    ("num_fmt", "start", "expected_labels"),
    [
        ("lowerLetter", 27, ["aa", "bb", "cc"]),
        ("lowerLetter", 52, ["zz", "aaa", "bbb"]),
        ("upperLetter", 52, ["ZZ", "AAA", "BBB"]),
    ],
)
def test_partition_docx_repeats_the_letter_rather_than_counting_in_base_26(
    tmp_path, num_fmt: str, start: int, expected_labels: list[str]
):
    # -- Word numbers a, b, ... z, aa, bb, ... zz, aaa; not spreadsheet-style (aa, ab, ac) --
    numbering_xml = _single_definition_numbering(_lvl_xml(0, num_fmt, "%1", start=start))
    path = _numbered_docx(
        tmp_path, [(f"item {n}", 1, 0) for n in range(3)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        f"{label} item {n}" for n, label in enumerate(expected_labels)
    ]


def test_partition_docx_falls_back_to_plain_text_when_numbering_is_unresolvable(tmp_path):
    numbering_xml = f"<w:numbering {_W_NS}/>"
    path = _numbered_docx(tmp_path, [("orphan", 1, 0)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "orphan")]


def _single_definition_numbering(*levels: str) -> str:
    """A numbering part whose only list, numId 1, has the given `w:lvl` definitions."""
    return (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0">' + "".join(levels) + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )


def test_partition_docx_continues_counting_across_num_ids_sharing_a_definition(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("b", 1, 0), ("c", 4, 0), ("d", 4, 0)])

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. b", "3. c", "4. d"]


def test_partition_docx_labels_a_list_whose_levels_are_in_a_list_style(tmp_path):
    # -- numId 2 uses the list style "Clauses" by reference, numId 1 is the list of that style --
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0"><w:numStyleLink w:val="Clauses"/></w:abstractNum>'
        '<w:abstractNum w:abstractNumId="1"><w:styleLink w:val="Clauses"/>'
        + _lvl_xml(0, "decimal", "%1.")
        + _lvl_xml(1, "decimal", "%1.%2.")
        + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(
        tmp_path,
        [("Scope", 2, 0), ("Purpose", 2, 1), ("Parties", 2, 1), ("Payment", 1, 0), ("Fees", 2, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        "1. Scope",
        "1.1. Purpose",
        "1.2. Parties",
        "2. Payment",
        "2.1. Fees",
    ]


@pytest.mark.parametrize(
    ("style_link", "bound_num_id", "expected"),
    [
        # -- two definitions name the style, and the style points to the second --
        ('<w:styleLink w:val="Clauses"/>', "2", "b) Scope"),
        # -- the style points to a definition that does not name it --
        ("", "2", "b) Scope"),
        # -- the style points to the list that uses it, so only the names are left --
        ('<w:styleLink w:val="Clauses"/>', "3", "2. Scope"),
        # -- the style points to a list that does not exist --
        ('<w:styleLink w:val="Clauses"/>', "9", "2. Scope"),
    ],
)
def test_partition_docx_finds_the_levels_of_a_list_style_through_the_style(
    tmp_path, style_link: str, bound_num_id: str, expected: str
):
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        f'<w:abstractNum w:abstractNumId="0">{style_link}'
        + _lvl_xml(0, "decimal", "%1.", start=2)
        + f'</w:abstractNum><w:abstractNum w:abstractNumId="1">{style_link}'
        + _lvl_xml(0, "lowerLetter", "%1)", start=2)
        + "</w:abstractNum>"
        '<w:abstractNum w:abstractNumId="2"><w:numStyleLink w:val="Clauses"/></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
        '<w:num w:numId="3"><w:abstractNumId w:val="2"/></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(tmp_path, [("Scope", 3, 0)], numbering_xml=numbering_xml)
    document = docx.Document(path)
    document.styles.element.append(
        parse_xml(
            f'<w:style {_W_NS} w:type="numbering" w:styleId="Clauses"><w:name w:val="Clauses"/>'
            f'<w:pPr><w:numPr><w:numId w:val="{bound_num_id}"/></w:numPr></w:pPr></w:style>'
        )
    )
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == expected


def test_partition_docx_does_not_label_a_list_that_references_a_missing_list_style(tmp_path):
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0"><w:numStyleLink w:val="Gone"/></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(tmp_path, [("Scope", 1, 0)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "Scope")]


def test_partition_docx_continues_the_shared_count_after_a_start_override(tmp_path):
    path = _numbered_docx(
        tmp_path, [("a", 1, 0), ("b", 1, 0), ("c", 3, 0), ("d", 3, 0), ("e", 1, 0)]
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. b", "5. c", "6. d", "7. e"]


@pytest.mark.parametrize(
    ("is_legal", "expected_labels"),
    [
        ("<w:isLgl/>", ["1.01", "1.02", "2.01"]),
        ('<w:isLgl w:val="0"/>', ["I.01", "I.02", "II.01"]),
        ("", ["I.01", "I.02", "II.01"]),
    ],
)
def test_partition_docx_shows_every_number_of_a_legal_level_as_decimal(
    tmp_path, is_legal: str, expected_labels: list[str]
):
    # -- Word's built-in "Article I. / Section 1.01 / (a)" list --
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "upperRoman", "Article %1."),
        _lvl_xml(1, "decimalZero", "Section %1.%2").replace("<w:lvlText", f"{is_legal}<w:lvlText"),
        _lvl_xml(2, "lowerLetter", "(%3)"),
    )
    path = _numbered_docx(
        tmp_path,
        [("Definitions", 1, 0), ("Affiliate", 1, 1), ("Agreement", 1, 1), ("scope", 1, 2)]
        + [("Term", 1, 0), ("Renewal", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    first, second, third = expected_labels
    assert [e.text for e in elements] == [
        "Article I. Definitions",
        f"Section {first} Affiliate",
        f"Section {second} Agreement",
        "(a) scope",
        "Article II. Term",
        f"Section {third} Renewal",
    ]


def test_partition_docx_labels_a_legal_level_below_one_in_a_format_it_cannot_render(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "thaiLetters", "第%1章"),
        _lvl_xml(1, "decimal", "%1.%2").replace("<w:lvlText", "<w:isLgl/><w:lvlText"),
    )
    path = _numbered_docx(
        tmp_path, [("总则", 1, 0), ("目的", 1, 1), ("范围", 1, 1)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["总则", "1.1 目的", "1.2 范围"]


@pytest.mark.parametrize("num_fmt", ["bullet", "none"])
def test_partition_docx_does_not_make_up_a_number_for_an_unnumbered_parent_of_a_legal_level(
    tmp_path, num_fmt: str
):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, num_fmt, ""),
        _lvl_xml(1, "decimal", "%1.%2").replace("<w:lvlText", "<w:isLgl/><w:lvlText"),
    )
    path = _numbered_docx(tmp_path, [("Scope", 1, 0), ("Fees", 1, 1)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Scope", "Fees"]


def test_partition_docx_restarts_numbered_children_after_a_bullet_parent(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "bullet", "•"), _lvl_xml(1, "decimal", "%2.")
    )
    path = _numbered_docx(
        tmp_path,
        [("A", 1, 0), ("x", 1, 1), ("B", 1, 0), ("y", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["A", "1. x", "B", "1. y"]


def test_partition_docx_restarts_a_child_level_at_its_override_value_each_time(tmp_path):
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        '<w:abstractNum w:abstractNumId="0">'
        + _lvl_xml(0, "decimal", "%1.")
        + _lvl_xml(1, "decimal", "%2.")
        + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/>'
        '<w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>'
        "</w:numbering>"
    )
    path = _numbered_docx(
        tmp_path,
        [("P", 1, 0), ("x", 1, 1), ("x2", 1, 1), ("Q", 1, 0), ("y", 1, 1), ("y2", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. P", "5. x", "6. x2", "2. Q", "5. y", "6. y2"]


def test_partition_docx_resolves_each_paragraph_against_its_own_numbering_definition(tmp_path):
    formats = ["decimal", "upperRoman", "lowerLetter"]
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        + "".join(
            f'<w:abstractNum w:abstractNumId="{n}">'
            + _lvl_xml(0, formats[n % 3], "%1.")
            + "</w:abstractNum>"
            for n in range(300)
        )
        + "".join(
            f'<w:num w:numId="{n + 1}"><w:abstractNumId w:val="{n}"/></w:num>' for n in range(300)
        )
        + "</w:numbering>"
    )
    path = _numbered_docx(
        tmp_path, [(f"item {n}", n + 1, 0) for n in range(300)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    expected_labels = {"decimal": "1.", "upperRoman": "I.", "lowerLetter": "a."}
    assert [e.text for e in elements] == [
        f"{expected_labels[formats[n % 3]]} item {n}" for n in range(300)
    ]


def test_partition_docx_uses_the_level_a_style_names_over_the_one_a_definition_links(tmp_path):
    linked = _lvl_xml(1, "lowerLetter", "%2)").replace(
        "<w:lvlText", '<w:pStyle w:val="LinkedStyle"/><w:lvlText'
    )
    numbering_xml = _single_definition_numbering(_lvl_xml(0, "decimal", "%1."), linked)
    path = _numbered_docx(tmp_path, [], numbering_xml=numbering_xml)
    document = docx.Document(path)
    for text in ("one", "two"):
        document.add_paragraph(text, style="LinkedStyle")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. one", "2. two"]


def _add_direct_num_pr(paragraph, num_id: int = 1, ilvl: int = 0) -> None:
    paragraph._p.get_or_add_pPr().append(
        parse_xml(f'<w:numPr {_W_NS}><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>')
    )


@pytest.mark.parametrize(
    "style", ["OutlinedStyle", "OutlinedChildStyle", "OutlinedGrandchildStyle"]
)
def test_partition_docx_labels_a_numbered_heading_without_making_it_a_list_item(
    tmp_path, style: str
):
    path = _numbered_docx(tmp_path, [("a", 1, 0)])
    document = docx.Document(path)
    document.add_paragraph("Heading text", style=style)
    _add_direct_num_pr(document.add_paragraph("c"))
    document.save(path)

    elements = partition_docx(path)

    assert [(isinstance(e, ListItem), e.text) for e in elements] == [
        (True, "1. a"),
        (False, "2. Heading text"),
        (True, "3. c"),
    ]


def test_partition_docx_labels_a_numbered_heading_that_a_style_name_maps_to_a_title(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    heading_style = document.styles["Heading 1"].element
    heading_style.get_or_add_pPr().append(
        parse_xml(f'<w:numPr {_W_NS}><w:numId w:val="1"/></w:numPr>')
    )
    document.add_paragraph("Overview", style="Heading 1")
    document.add_paragraph("Scope", style="Heading 1")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(Title, "1. Overview"), (Title, "2. Scope")]


def test_partition_docx_shifts_link_offsets_past_a_numbered_headings_label(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    heading = document.add_paragraph("", style="OutlinedStyle")
    url_id = document.part.relate_to(
        "https://example.com/",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    heading._p.append(
        parse_xml(
            f'<w:hyperlink {_W_NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'relationships" r:id="{url_id}"><w:r><w:t>example</w:t></w:r></w:hyperlink>'
        )
    )
    document.save(path)

    (element,) = partition_docx(path)

    (link,) = element.metadata.links
    assert not isinstance(element, ListItem)
    assert element.text == "1. example"
    assert element.text[link["start_index"] :][: len(link["text"])] == "example"


def test_partition_docx_restarts_a_child_level_after_a_numbered_heading(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("x", 1, 2)])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("Heading text", style="OutlinedStyle"), ilvl=1)
    _add_direct_num_pr(document.add_paragraph("c"), ilvl=2)
    document.save(path)

    elements = partition_docx(path)

    assert [(isinstance(e, ListItem), e.text) for e in elements] == [
        (True, "1. a"),
        (True, "i. x"),
        (False, "a) Heading text"),
        (True, "i. c"),
    ]


@pytest.mark.parametrize("style", ["Title", "Subtitle"])
def test_partition_docx_labels_a_numbered_title_style_that_has_no_outline_level(
    tmp_path, style: str
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    style_element = document.styles[style].element
    for outline in style_element.xpath("./w:pPr/w:outlineLvl"):
        outline.getparent().remove(outline)
    _add_direct_num_pr(document.add_paragraph("Overview", style=style))
    _add_direct_num_pr(document.add_paragraph("an item"))
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Title, "1. Overview"),
        (ListItem, "2. an item"),
    ]


@pytest.mark.parametrize(
    ("level", "is_heading"), [("0", True), ("8", True), ("9", False), ("10", False)]
)
def test_partition_docx_treats_outline_levels_zero_to_eight_as_headings(
    tmp_path, level: str, is_heading: bool
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    paragraph = document.add_paragraph("text")
    _add_direct_num_pr(paragraph)
    paragraph._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {_W_NS} w:val="{level}"/>'))
    document.save(path)

    (element,) = partition_docx(path)

    assert (isinstance(element, ListItem), element.text) == (not is_heading, "1. text")


@pytest.mark.parametrize("style", ["List Paragraph", "List Number", "List Bullet"])
def test_partition_docx_does_not_let_a_list_style_turn_a_numbered_heading_back_into_a_list_item(
    tmp_path, style: str
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    paragraph = document.add_paragraph("Overview", style=style)
    _add_direct_num_pr(paragraph)
    paragraph._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {_W_NS} w:val="0"/>'))
    document.save(path)

    (element,) = partition_docx(path)

    assert (isinstance(element, ListItem), element.text) == (False, "1. Overview")


def test_partition_docx_resolves_a_long_style_chain_in_linear_time(tmp_path, monkeypatch):
    style_count = 60
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    previous = document.styles["OutlinedStyle"]
    for n in range(style_count):
        style = document.styles.add_style(f"Chain{n}", WD_STYLE_TYPE.PARAGRAPH)
        style.base_style = previous
        previous = style
        _add_direct_num_pr(document.add_paragraph(f"heading {n}", style=f"Chain{n}"))
    document.save(path)
    hops = 0
    in_lookup = False
    base_style = _CharacterStyle.base_style
    outline_lookup = _DocxPartitioner._style_has_outline_level

    def counting_base_style(self):
        nonlocal hops
        hops += in_lookup
        return base_style.fget(self)

    def tracked_outline_lookup(self, style):
        nonlocal in_lookup
        in_lookup = True
        try:
            return outline_lookup(self, style)
        finally:
            in_lookup = False

    monkeypatch.setattr(_CharacterStyle, "base_style", property(counting_base_style))
    monkeypatch.setattr(_DocxPartitioner, "_style_has_outline_level", tracked_outline_lookup)

    elements = partition_docx(path)

    assert not any(isinstance(e, ListItem) for e in elements)
    assert hops <= 3 * style_count


def test_partition_docx_labels_a_numbered_paragraph_that_is_classified_by_its_text(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    document.add_paragraph("Short heading", style="OutlinedStyle")
    document.add_paragraph(
        "The committee reviewed the proposal and approved the budget for the coming year.",
        style="OutlinedStyle",
    )
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Text, "1. Short heading"),
        (
            NarrativeText,
            "2. The committee reviewed the proposal and approved the budget for the coming year.",
        ),
    ]


def test_partition_docx_does_not_label_or_count_a_heading_that_turns_numbering_off(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0)])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("Unnumbered heading", style="Heading 1"), num_id=0)
    _add_direct_num_pr(document.add_paragraph("c"))
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (ListItem, "1. a"),
        (Title, "Unnumbered heading"),
        (ListItem, "2. c"),
    ]


def test_partition_docx_labels_only_the_first_fragment_of_a_paragraph_split_by_a_page_break(
    tmp_path,
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    paragraph = document.add_paragraph("", style="OutlinedStyle")
    for run_xml in (
        "<w:r %s><w:t>before</w:t></w:r>",
        "<w:r %s><w:lastRenderedPageBreak/></w:r>",
        "<w:r %s><w:t>after</w:t></w:r>",
    ):
        paragraph._p.append(parse_xml(run_xml % _W_NS))
    _add_direct_num_pr(document.add_paragraph("next"))
    document.save(path)

    elements = [e for e in partition_docx(path) if not isinstance(e, PageBreak)]

    assert [e.text for e in elements] == ["1. before", "after", "2. next"]


def test_partition_docx_treats_a_directly_numbered_paragraph_in_an_outlined_style_as_a_heading(
    tmp_path,
):
    path = _numbered_docx(tmp_path, [("a", 1, 0)])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("x", style="OutlinedStyle"))
    document.save(path)

    elements = partition_docx(path)

    assert [(isinstance(e, ListItem), e.text) for e in elements] == [
        (True, "1. a"),
        (False, "2. x"),
    ]


def test_partition_docx_treats_a_directly_numbered_heading_style_paragraph_as_a_title(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("Overview", style="Heading 1"))
    _add_direct_num_pr(document.add_paragraph("Scope", style="Heading 1"))
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(Title, "1. Overview"), (Title, "2. Scope")]


@pytest.mark.parametrize("style", ["Caption", "Quote", "No Spacing", "List Paragraph"])
def test_partition_docx_keeps_a_directly_numbered_paragraph_in_a_non_heading_style_a_list_item(
    tmp_path, style: str
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("item", style=style))
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "1. item")]


def test_partition_docx_uses_the_own_outline_level_of_a_directly_numbered_paragraph(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    for text, style, level in [
        ("heading by paragraph", "Normal", 1),
        ("list item by paragraph", "OutlinedStyle", 9),
    ]:
        paragraph = document.add_paragraph(text, style=style)
        _add_direct_num_pr(paragraph)
        paragraph._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {_W_NS} w:val="{level}"/>'))
    document.save(path)

    elements = partition_docx(path)

    assert [(isinstance(e, ListItem), e.text) for e in elements] == [
        (False, "1. heading by paragraph"),
        (True, "2. list item by paragraph"),
    ]


def test_partition_docx_uses_the_paragraphs_own_outline_level_over_its_styles(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    for text, style, level in [
        ("heading by paragraph", "NumberedStyle", 1),
        ("list item by paragraph", "OutlinedStyle", 9),
    ]:
        paragraph = document.add_paragraph(text, style=style)
        paragraph._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {_W_NS} w:val="{level}"/>'))
    document.save(path)

    elements = partition_docx(path)

    assert [(isinstance(e, ListItem), e.text) for e in elements] == [
        (False, "1. heading by paragraph"),
        (True, "2. list item by paragraph"),
    ]


def test_partition_docx_lets_the_nearest_style_outline_level_decide(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    document.add_paragraph("body text", style="BodyOverChildStyle")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "1. body text")]


@pytest.mark.parametrize("level", ["x", "", "-1", "10"])
def test_partition_docx_ignores_an_outline_level_outside_zero_to_eight(tmp_path, level: str):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    document.styles["BodyOutlineStyle"].element.xpath("./w:pPr/w:outlineLvl")[0].set(
        qn("w:val"), level
    )
    document.add_paragraph("item", style="BodyOutlineStyle")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "1. item")]


def test_partition_docx_treats_a_numbered_body_text_outline_level_as_a_list_item(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    document.add_paragraph("body", style="BodyOutlineStyle")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "1. body")]


def test_partition_docx_still_numbers_a_section_break_paragraph_that_has_text(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("b", 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    document.paragraphs[1]._p.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. b", "3. c"]


def test_partition_docx_counts_an_empty_numbered_paragraph(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0)])

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "3. c"]


def test_partition_docx_does_not_count_an_empty_paragraph_that_holds_a_section_break(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    section_break = document.paragraphs[1]._p.get_or_add_pPr()
    section_break.append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. c"]


@pytest.mark.parametrize(
    "content",
    [
        "<w:drawing/>",
        "<w:pict/>",
        "<w:object/>",
        "<w:tab/>",
        "<w:cr/>",
        "<w:ptab/>",
        "<w:noBreakHyphen/>",
        '<w:footnoteReference w:id="1"/>',
        '<w:endnoteReference w:id="1"/>',
        '<w:fldChar w:fldCharType="begin"/>',
    ],
)
def test_partition_docx_counts_a_section_break_paragraph_that_holds_non_text_content(
    tmp_path, content: str
):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    paragraph = document.paragraphs[1]._p
    paragraph.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    paragraph.append(parse_xml(f"<w:r {_W_NS}>{content}</w:r>"))
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "3. c"]


@pytest.mark.parametrize("whitespace", [" ", "\u00a0", "\u2003"])
def test_partition_docx_counts_a_section_break_paragraph_that_holds_whitespace(
    tmp_path, whitespace: str
):
    path = _numbered_docx(tmp_path, [("a", 1, 0), (whitespace, 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    document.paragraphs[1]._p.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "3. c"]


def test_partition_docx_extracts_a_numbered_paragraph_in_a_style_based_on_a_numbering_style(
    tmp_path,
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    numbering_style = document.styles.add_style("ListStyle", WD_STYLE_TYPE.LIST)
    style = document.styles.add_style("Clause", WD_STYLE_TYPE.PARAGRAPH)
    style.element.insert(1, parse_xml(f'<w:basedOn {_W_NS} w:val="{numbering_style.style_id}"/>'))
    _add_direct_num_pr(document.add_paragraph("Scope", style="Clause"))
    document.add_paragraph("after")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. Scope", "after"]


def test_partition_docx_counts_a_section_break_paragraph_whose_text_follows_a_page_break(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    paragraph = document.paragraphs[1]._p
    paragraph.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    paragraph.append(parse_xml(f"<w:r {_W_NS}><w:rPr><w:b/></w:rPr></w:r>"))
    paragraph.append(parse_xml(f"<w:r {_W_NS}><w:lastRenderedPageBreak/><w:t>b text</w:t></w:r>"))
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements if not isinstance(e, PageBreak)] == [
        "1. a",
        "2. b text",
        "3. c",
    ]


def test_partition_docx_counts_a_section_break_paragraph_whose_text_is_in_a_content_control(
    tmp_path,
):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0), ("c1", 1, 1)])
    document = docx.Document(path)
    paragraph = document.paragraphs[1]._p
    paragraph.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    paragraph.append(
        parse_xml(f"<w:sdt {_W_NS}><w:sdtContent><w:r><w:t>b</w:t></w:r></w:sdtContent></w:sdt>")
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. b", "3. c", "a) c1"]


def test_partition_docx_counts_a_section_break_paragraph_that_holds_only_an_equation(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("", 1, 0), ("c", 1, 0)])
    document = docx.Document(path)
    paragraph = document.paragraphs[1]._p
    paragraph.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    paragraph.append(
        parse_xml(
            '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:r><m:t>x</m:t></m:r></m:oMath>"
        )
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. a", "2. x", "3. c"]


def test_partition_docx_exposes_the_paragraph_style_name(tmp_path):
    path = tmp_path / "styles.docx"
    document = docx.Document()
    document.add_paragraph("Report title", style="Title")
    document.add_heading("Chapter", level=1)
    document.add_heading("Section", level=2)
    document.add_paragraph("Some narrative text.")
    document.save(path)

    elements = partition_docx(str(path))

    assert [(e.text, e.metadata.category_depth, e.metadata.style_name) for e in elements] == [
        ("Report title", 0, "Title"),
        ("Chapter", 0, "Heading 1"),
        ("Section", 1, "Heading 2"),
        ("Some narrative text.", 0, "Normal"),
    ]


def test_partition_docx_keeps_the_heading_depth_of_a_directly_numbered_heading(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    for text, style in [("Chapter", "Heading 1"), ("Section", "Heading 2")]:
        _add_direct_num_pr(document.add_paragraph(text, style=style))
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text, e.metadata.category_depth) for e in elements] == [
        (Title, "1. Chapter", 0),
        (Title, "2. Section", 1),
    ]


def test_partition_docx_gives_a_numbered_heading_one_style_depth_whatever_its_list_level(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    _add_direct_num_pr(document.add_paragraph("Chapter", style="Heading 1"), ilvl=1)
    _add_direct_num_pr(document.add_paragraph("Section", style="Heading 2"), ilvl=0)
    document.save(path)

    elements = partition_docx(path)

    assert [(e.text, e.metadata.category_depth) for e in elements] == [
        ("a) Chapter", 0),
        ("1. Section", 1),
    ]
    assert elements[1].metadata.parent_id == elements[0].id


def test_partition_docx_restarts_the_child_level_after_a_split_section_break_paragraph(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0), ("a1", 1, 1), ("", 1, 0), ("b1", 1, 1)])
    document = docx.Document(path)
    paragraph = document.paragraphs[2]._p
    paragraph.get_or_add_pPr().append(
        parse_xml(f'<w:sectPr {_W_NS}><w:pgSz w:w="15840" w:h="12240"/></w:sectPr>')
    )
    paragraph.append(parse_xml(f"<w:r {_W_NS}><w:rPr><w:b/></w:rPr></w:r>"))
    paragraph.append(parse_xml(f"<w:r {_W_NS}><w:lastRenderedPageBreak/><w:t>b</w:t></w:r>"))
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements if not isinstance(e, PageBreak)] == [
        "1. a",
        "a) a1",
        "2. b",
        "a) b1",
    ]


def test_partition_docx_keeps_a_list_style_when_numbering_is_disabled_on_an_outlined_paragraph(
    tmp_path,
):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    paragraph = document.add_paragraph("x", style="List Paragraph")
    _add_direct_num_pr(paragraph, num_id=0)
    paragraph._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {_W_NS} w:val="0"/>'))
    document.save(path)

    (element,) = partition_docx(path)

    assert (type(element), element.text) == (ListItem, "x")


def test_partition_docx_keeps_counting_child_levels_when_level_restart_is_zero(tmp_path):
    no_restart = _lvl_xml(1, "decimal", "%2.").replace(
        "<w:numFmt", '<w:lvlRestart w:val="0"/><w:numFmt'
    )
    numbering_xml = _single_definition_numbering(_lvl_xml(0, "decimal", "%1."), no_restart)
    path = _numbered_docx(
        tmp_path,
        [("P", 1, 0), ("x", 1, 1), ("Q", 1, 0), ("y", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["1. P", "1. x", "2. Q", "2. y"]


def test_partition_docx_counts_a_numbered_paragraph_inside_a_table(tmp_path):
    path = _numbered_docx(tmp_path, [("a", 1, 0)])
    document = docx.Document(path)
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.paragraphs[0].text = "in table"
    cell.paragraphs[0]._p.get_or_add_pPr().append(
        parse_xml(f'<w:numPr {_W_NS}><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>')
    )
    document.add_paragraph("c")._p.get_or_add_pPr().append(
        parse_xml(f'<w:numPr {_W_NS}><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>')
    )
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements if isinstance(e, ListItem)] == ["1. a", "3. c"]


def _cell_xml(*paragraphs: str | tuple[str, int, int], properties: str = "") -> str:
    """XML of a `w:tc`: an item is the text of a paragraph, its `(text, num_id, ilvl)`, or XML."""

    def content_xml(item: str | tuple[str, int, int]) -> str:
        if isinstance(item, str):
            return item if item.startswith("<") else f"<w:p>{_r(item)}</w:p>"
        text, num_id, ilvl = item
        num_pr = f'<w:numPr><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
        return f"<w:p><w:pPr>{num_pr}</w:pPr>{_r(text) if text else ''}</w:p>"

    return f"<w:tc><w:tcPr>{properties}</w:tcPr>{''.join(map(content_xml, paragraphs))}</w:tc>"


def _rows_xml(*rows: list[str]) -> str:
    """XML of a `w:tbl` with the `w:tc` elements in each of `rows`."""
    return f"<w:tbl {_W_NS}>{''.join(f'<w:tr>{chr(10).join(row)}</w:tr>' for row in rows)}</w:tbl>"


def _numbered_docx_with_table(tmp_path: pathlib.Path, table_xml: str) -> str:
    """Path of a DOCX with a list item "before", the table, and a list item "after" it."""
    path = _numbered_docx(tmp_path, [("before", 1, 0), ("after", 1, 0)])
    document = docx.Document(path)
    document.paragraphs[0]._p.addnext(parse_xml(table_xml))
    document.save(path)
    return path


@pytest.mark.parametrize(
    ("table_xml", "expected_text", "expected_html", "expected_after"),
    [
        pytest.param(
            _rows_xml(
                [_cell_xml("No."), _cell_xml("Step")],
                [_cell_xml(("", 1, 0)), _cell_xml("Open the valve")],
                [_cell_xml(("", 1, 0)), _cell_xml("Check the pump")],
            ),
            "No. Step 2. Open the valve 3. Check the pump",
            "<tr><td>No.</td><td>Step</td></tr>"
            "<tr><td>2.</td><td>Open the valve</td></tr>"
            "<tr><td>3.</td><td>Check the pump</td></tr>",
            "4. after",
            id="column-of-row-numbers",
        ),
        pytest.param(
            _rows_xml(
                [_cell_xml(("Term", 1, 0)), _cell_xml("Annex A")],
                [_cell_xml(("Two years", 1, 1), ("From May", 1, 1)), _cell_xml(("Rent", 1, 0))],
                [_cell_xml(("Monthly", 1, 1)), _cell_xml("")],
            ),
            "2. Term Annex A a) Two years b) From May 3. Rent a) Monthly",
            "<tr><td>2. Term</td><td>Annex A</td></tr>"
            "<tr><td>a) Two years b) From May</td><td>3. Rent</td></tr>"
            "<tr><td>a) Monthly</td><td/></tr>",
            "4. after",
            id="nested-levels-that-restart",
        ),
        pytest.param(
            _rows_xml([_cell_xml(("Restarted", 3, 0)), _cell_xml(("Next", 3, 0))]),
            "5. Restarted 6. Next",
            "<tr><td>5. Restarted</td><td>6. Next</td></tr>",
            "7. after",
            id="start-override",
        ),
        pytest.param(
            _rows_xml(
                [
                    _cell_xml(("Wide", 1, 0), properties='<w:gridSpan w:val="2"/>'),
                    _cell_xml(("Tall", 1, 0), properties='<w:vMerge w:val="restart"/>'),
                ],
                [
                    _cell_xml("a"),
                    _cell_xml(("b", 1, 0)),
                    # -- Word doesn't show what is in a cell that continues the one above it --
                    _cell_xml(("", 1, 0), properties="<w:vMerge/>"),
                ],
            ),
            "2. Wide 3. Tall a 4. b",
            '<tr><td colspan="2">2. Wide</td><td rowspan="2">3. Tall</td></tr>'
            "<tr><td>a</td><td>4. b</td></tr>",
            "5. after",
            id="merged-cells",
        ),
        pytest.param(
            _rows_xml(
                [
                    _cell_xml(
                        ("Outer", 1, 0),
                        _rows_xml([_cell_xml(("Inner", 1, 1)), _cell_xml(("", 1, 1))]),
                        ("Last", 1, 0),
                    )
                ]
            ),
            "2. Outer a) Inner b) 3. Last",
            "<tr><td>2. Outer a) Inner b) 3. Last</td></tr>",
            "4. after",
            id="nested-table",
        ),
        pytest.param(
            _rows_xml([_cell_xml(("Milk", 2, 0), ("Bread", 2, 0)), _cell_xml("Shop")]),
            "Milk Bread Shop",
            "<tr><td>Milk Bread</td><td>Shop</td></tr>",
            "2. after",
            id="bullets-stay-unlabeled",
        ),
        pytest.param(
            _rows_xml(
                [
                    _cell_xml('<w:p><w:pPr><w:pStyle w:val="NumberedStyle"/></w:pPr></w:p>'),
                    _cell_xml(
                        '<w:p><w:pPr><w:pStyle w:val="NumberedStyle"/></w:pPr>'
                        "<w:r><w:tab/><w:t> Indented </w:t></w:r></w:p>"
                    ),
                ]
            ),
            "2. 3. Indented",
            "<tr><td>2.</td><td>3. Indented</td></tr>",
            "4. after",
            id="numbered-by-style",
        ),
        # -- like an empty numbered paragraph in the body, which gives no element --
        pytest.param(
            _rows_xml([_cell_xml(("One", 1, 0), ("", 1, 0), ("Three", 1, 0), ("", 1, 0))]),
            "2. One 4. Three",
            "<tr><td>2. One 4. Three</td></tr>",
            "6. after",
            id="empty-paragraph-beside-text",
        ),
    ],
)
def test_partition_docx_shows_the_automatic_numbers_in_a_table(
    table_xml: str,
    expected_text: str,
    expected_html: str,
    expected_after: str,
    tmp_path: pathlib.Path,
):
    path = _numbered_docx_with_table(tmp_path, table_xml)

    before, table, after = partition_docx(path)

    assert before.text == "1. before"
    assert isinstance(table, Table)
    assert table.text == expected_text
    assert table.metadata.text_as_html == f"<table>{expected_html}</table>"
    assert after.text == expected_after


def test_partition_docx_puts_the_number_before_the_text_of_the_paragraph_in_a_table_cell(tmp_path):
    """Not before the text of a text box anchored in it, nor on a second paragraph of the cell."""
    numbered = (
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        f"{_r('Pump')}<w:r>{_text_box_xml(_box_paragraph_xml('In the box'))}</w:r></w:p>"
    )
    table_xml = _rows_xml([_cell_xml(numbered, "Plain")]).replace("<w:tbl ", f"<w:tbl {_SHAPE_NS} ")
    path = _numbered_docx_with_table(tmp_path, table_xml.replace(f" {_W_NS}", "", 1))

    table = partition_docx(path)[1]

    assert table.text == "2. Pump In the box Plain"
    assert table.metadata.text_as_html == (
        "<table><tr><td>2. Pump In the box Plain</td></tr></table>"
    )


@pytest.mark.parametrize(
    ("content_xml", "expected"),
    [
        pytest.param(
            lambda: _box_paragraph_xml(
                "", None, _text_box_xml(_table_xml(_box_paragraph_xml("Hidden")))
            ),
            "2.",
            id="table-in-a-text-box",
        ),
        pytest.param(
            lambda: _box_paragraph_xml(
                "",
                None,
                '<mc:AlternateContent><mc:Choice Requires="wps"/><mc:Fallback>'
                f"{_vml_text_box_xml(_box_paragraph_xml('Hidden'))}</mc:Fallback></mc:AlternateContent>",
            ),
            "2.",
            id="text-box-only-in-the-fallback",
        ),
        pytest.param(
            lambda: (
                f"<w:tbl><w:tr>{_cell_xml('')}</w:tr>"
                f"<w:tr>{_cell_xml('Hidden', properties='<w:vMerge/>')}</w:tr></w:tbl>"
            ),
            "2.",
            id="continued-cell-of-a-nested-table",
        ),
        # -- text that is part of the output still hides the number --
        pytest.param(
            lambda: _box_paragraph_xml("", None, _text_box_xml(_box_paragraph_xml("Shown"))),
            "Shown",
            id="paragraph-in-a-text-box",
        ),
        pytest.param(
            lambda: _content_control_xml(_box_paragraph_xml("Shown")),
            "Shown",
            id="content-control",
        ),
        pytest.param(
            lambda: f"<w:tbl><w:tr>{_cell_xml('Shown')}{_cell_xml('')}</w:tr></w:tbl>",
            "Shown",
            id="nested-table",
        ),
        pytest.param(
            lambda: _box_paragraph_xml("Shown") + _table_xml(_box_paragraph_xml("")),
            "Shown",
            id="paragraph-before-an-empty-nested-table",
        ),
    ],
)
def test_partition_docx_hides_the_number_of_an_empty_paragraph_only_beside_text_it_shows(
    content_xml: Callable[[], str], expected: str, tmp_path: pathlib.Path
):
    cell_xml = _cell_xml(("", 1, 0), content_xml())
    table_xml = f"<w:tbl {_SHAPE_NS}><w:tr>{cell_xml}</w:tr></w:tbl>"
    path = _numbered_docx_with_table(tmp_path, table_xml)

    _, table, after = partition_docx(path)

    assert table.text == expected
    assert table.metadata.text_as_html == f"<table><tr><td>{expected}</td></tr></table>"
    assert after.text == "3. after"


def test_partition_docx_reads_each_paragraph_of_nested_table_cells_a_fixed_number_of_times(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    """However deep the cells are nested, also when none of them has text."""
    from unstructured.partition import docx as docx_module

    read_text = docx_module._PARAGRAPH_TEXT_XPATH
    n_reads: Counter[Any] = Counter()

    def counting_read_text(p: Any, **kwargs: Any) -> Any:
        n_reads[p] += 1
        return read_text(p, **kwargs)

    monkeypatch.setattr(docx_module, "_PARAGRAPH_TEXT_XPATH", counting_read_text)

    def most_reads_of_a_paragraph(depth: int, n_inner: int) -> int:
        cell_xml = _cell_xml(*[("", 1, 0)] * n_inner)
        for _ in range(depth - 1):
            cell_xml = _cell_xml(("", 1, 0), f"<w:tbl><w:tr>{cell_xml}</w:tr></w:tbl>")
        path = _numbered_docx_with_table(tmp_path, _rows_xml([cell_xml]))
        n_reads.clear()

        _, table, after = partition_docx(path)

        n_numbers = depth - 1 + n_inner
        assert table.text == " ".join(f"{n}." for n in range(2, n_numbers + 2))
        assert after.text == f"{n_numbers + 2}. after"
        return max(n_reads.values())

    assert most_reads_of_a_paragraph(12, 20) == most_reads_of_a_paragraph(2, 3)


def test_partition_docx_does_not_number_the_text_of_a_header(tmp_path):
    path = _numbered_docx(tmp_path, [("body", 1, 0)])
    document = docx.Document(path)
    header = document.sections[0].header
    header.paragraphs[0].text = "line"
    _add_direct_num_pr(header.paragraphs[0])
    header.paragraphs[0]._p.addnext(parse_xml(_rows_xml([_cell_xml(("cell", 1, 0))])))
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["line\ncell", "1. body"]


def test_partition_docx_keeps_the_automatic_numbers_with_their_rows_when_chunking(tmp_path):
    steps = ["Open the valve", "Check the pump", "Close the valve"]
    rows = [[_cell_xml(("", 1, 0)), _cell_xml(step)] for step in steps]
    path = _numbered_docx_with_table(tmp_path, _rows_xml(*rows))
    table = partition_docx(path)[1]

    chunks = chunk_by_title([table], max_characters=50)

    assert [(c.text, c.metadata.text_as_html) for c in chunks] == [
        (
            "2. Open the valve 3. Check the pump",
            "<table><tr><td>2.</td><td>Open the valve</td></tr>"
            "<tr><td>3.</td><td>Check the pump</td></tr></table>",
        ),
        ("4. Close the valve", "<table><tr><td>4.</td><td>Close the valve</td></tr></table>"),
    ]


def test_partition_docx_shifts_link_offsets_past_the_generated_label(tmp_path):
    path = _numbered_docx(tmp_path, [("", 1, 0)])
    document = docx.Document(path)
    url_id = document.part.relate_to(
        "https://example.com/",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    document.paragraphs[-1]._p.append(
        parse_xml(
            f'<w:hyperlink {_W_NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'relationships" r:id="{url_id}"><w:r><w:t>example</w:t></w:r></w:hyperlink>'
        )
    )
    document.save(path)

    (element,) = partition_docx(path)

    (link,) = element.metadata.links
    assert element.text == "1. example"
    assert element.text[link["start_index"] :][: len(link["text"])] == "example"


@pytest.mark.parametrize(
    ("before", "link_texts", "expected_text", "expected_links"),
    [
        ("\u2022 Read the ", ["guide"], "Read the guide", [("guide", 9, 0)]),
        # -- the link itself contains the removed bullet --
        ("", ["\u2022 guide"], "guide", [("guide", 0, 0)]),
        ("\u2022", [" guide", " two"], "guide two", [("guide", 0, 0), (" two", 5, 1)]),
        # -- nothing is left of a link on only the bullet --
        ("", ["\u2022 ", "guide"], "guide", [("guide", 0, 1)]),
        # -- the text that is left repeats the removed bullet --
        ("", ["\u2022", " \u2022"], "\u2022", [("\u2022", 0, 1)]),
        # -- trailing whitespace is removed from the text too --
        ("\u2022 Read the ", ["guide  "], "Read the guide", [("guide", 9, 0)]),
    ],
)
def test_partition_docx_fits_links_to_the_text_left_after_removing_a_bullet(
    tmp_path, before, link_texts, expected_text, expected_links
):
    path = str(tmp_path / "bullet-link.docx")
    document = docx.Document()
    paragraph = document.add_paragraph(before, style="List Bullet")
    for i, link_text in enumerate(link_texts):
        url_id = document.part.relate_to(
            f"https://example.com/{i}",
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
            is_external=True,
        )
        paragraph._p.append(
            parse_xml(
                f'<w:hyperlink {_W_NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/'
                f'2006/relationships" r:id="{url_id}"><w:r><w:t xml:space="preserve">{link_text}'
                "</w:t></w:r></w:hyperlink>"
            )
        )
    document.save(path)

    (element,) = partition_docx(path)

    metadata = element.metadata
    assert isinstance(element, ListItem)
    assert element.text == expected_text
    assert metadata.links == [
        {"text": text, "url": f"https://example.com/{i}", "start_index": start_index}
        for text, start_index, i in expected_links
    ]
    assert metadata.link_texts == [link["text"] for link in metadata.links]
    assert metadata.link_urls == [link["url"] for link in metadata.links]
    for text, start_index, _ in expected_links:
        assert element.text[start_index:].startswith(text)


def test_partition_docx_drops_the_link_metadata_of_a_link_on_only_the_removed_bullet(tmp_path):
    path = str(tmp_path / "bullet-only-link.docx")
    document = docx.Document()
    paragraph = document.add_paragraph(style="List Bullet")
    url_id = document.part.relate_to(
        "https://example.com/",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    paragraph._p.append(
        parse_xml(
            f'<w:hyperlink {_W_NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'relationships" r:id="{url_id}"><w:r><w:t>\u2022</w:t></w:r></w:hyperlink>'
        )
    )
    paragraph.add_run(" guide")
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == "guide"
    assert element.metadata.links is None
    assert element.metadata.link_texts is None
    assert element.metadata.link_urls is None


def test_partition_docx_ignores_a_list_level_outside_the_range_word_defines(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "decimal", "%1."), _lvl_xml(10_000_000, "decimal", "%1.")
    )
    path = _numbered_docx(tmp_path, [("deep", 1, 10_000_000)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [(ListItem, "deep")]


def test_partition_docx_ignores_a_list_start_value_beyond_what_word_allows(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "lowerLetter", "%1.", start=900_000_000)
    )
    path = _numbered_docx(tmp_path, [("letters", 1, 0)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["letters"]


@pytest.mark.parametrize(
    ("num_fmt", "start", "expected_labels"),
    [
        ("ordinal", 1, ["1st", "2nd", "3rd", "4th"]),
        ("ordinal", 11, ["11th", "12th", "13th", "14th"]),
        ("decimalEnclosedCircle", 1, ["①", "②", "③", "④"]),
        ("decimalEnclosedCircle", 19, ["⑲", "⑳", "21", "22"]),
    ],
)
def test_partition_docx_renders_ordinal_and_circled_number_formats(
    tmp_path, num_fmt: str, start: int, expected_labels: list[str]
):
    numbering_xml = _single_definition_numbering(_lvl_xml(0, num_fmt, "%1", start=start))
    path = _numbered_docx(
        tmp_path, [(f"item {n}", 1, 0) for n in range(4)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        f"{label} item {n}" for n, label in enumerate(expected_labels)
    ]


@pytest.mark.parametrize(
    ("num_fmt", "start", "expected_labels"),
    [
        ("arabicAlpha", 1, ["أ.", "ب.", "ت.", "ث."]),
        ("arabicAlpha", 27, ["و.", "ي.", "أأ.", "بب."]),
        ("arabicAbjad", 1, ["أ.", "ب.", "ج.", "د."]),
        ("arabicAbjad", 27, ["ظ.", "غ.", "أأ.", "بب."]),
    ],
)
def test_partition_docx_renders_arabic_letter_number_formats(
    tmp_path, num_fmt: str, start: int, expected_labels: list[str]
):
    numbering_xml = _single_definition_numbering(_lvl_xml(0, num_fmt, "%1.", start=start))
    path = _numbered_docx(
        tmp_path, [(f"بند {n}", 1, 0) for n in range(4)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        f"{label} بند {n}" for n, label in enumerate(expected_labels)
    ]


@pytest.mark.parametrize(
    ("num_fmt", "start", "expected_labels"),
    [
        ("ganada", 1, ["가.", "나.", "다.", "라."]),
        ("ganada", 13, ["파.", "하.", "가.", "나."]),
        ("chosung", 1, ["ㄱ.", "ㄴ.", "ㄷ.", "ㄹ."]),
        ("chosung", 13, ["ㅍ.", "ㅎ.", "ㄱ.", "ㄴ."]),
    ],
)
def test_partition_docx_renders_korean_letter_number_formats(
    tmp_path, num_fmt: str, start: int, expected_labels: list[str]
):
    numbering_xml = _single_definition_numbering(_lvl_xml(0, num_fmt, "%1.", start=start))
    path = _numbered_docx(
        tmp_path, [(f"항목 {n}", 1, 0) for n in range(4)], numbering_xml=numbering_xml
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        f"{label} 항목 {n}" for n, label in enumerate(expected_labels)
    ]


def test_partition_docx_renders_a_nested_label_that_refers_to_a_restarted_korean_letter(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "ganada", "%1.", start=14), _lvl_xml(1, "chosung", "%1-%2.", start=14)
    )
    path = _numbered_docx(
        tmp_path,
        [("상위", 1, 0), ("상위", 1, 0), ("하위", 1, 1), ("하위", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["하. 상위", "가. 상위", "가-ㅎ. 하위", "가-ㄱ. 하위"]


@pytest.mark.parametrize(
    ("num_fmt", "labels_by_number"),
    [
        (
            "chineseCounting",
            {0: "○", 1: "一", 10: "十", 11: "十一", 20: "二十", 21: "二十一", 99: "九十九",
             100: "一○○", 101: "一○一", 1000: "一○○○"},
        ),
        (
            "chineseCountingThousand",
            {0: "〇", 1: "一", 10: "十", 19: "十九", 21: "二十一", 100: "一百", 101: "一百〇一",
             110: "一百一十", 1001: "一千〇一", 1010: "一千〇一十", 10000: "一万",
             10005: "一万〇五", 10101: "一万〇一百〇一"},
        ),
        (
            "chineseLegalSimplified",
            {0: "零", 1: "壹", 10: "壹拾", 11: "壹拾壹", 21: "贰拾壹", 101: "壹佰零壹",
             1000: "壹仟", 10005: "壹萬零伍"},
        ),
        (
            "japaneseCounting",
            {0: "〇", 1: "一", 10: "十", 21: "二十一", 100: "百", 101: "百一", 110: "百十",
             999: "九百九十九", 1100: "千百", 10000: "一万", 11100: "一万一千百"},
        ),
        ("ideographDigital", {0: "〇", 1: "一", 10: "一〇", 21: "二一", 101: "一〇一"}),
        ("ideographTraditional", {0: "0", 1: "甲", 10: "癸", 11: "11"}),
        ("ideographZodiac", {1: "子", 11: "\u620d", 12: "亥", 13: "13"}),
        ("decimalFullWidth", {0: "\uff10", 1: "\uff11", 10: "\uff11\uff10"}),
        ("koreanDigital", {1: "일", 9: "구", 10: "일영", 20: "이영"}),
        ("koreanDigital2", {1: "一", 9: "九", 10: "一零", 20: "二零"}),
        (
            "koreanCounting",
            {1: "일", 10: "십", 11: "십일", 21: "이십일", 100: "백", 111: "백십일", 1000: "천",
             9999: "구천구백구십구"},
        ),
        (
            "koreanLegal",
            {1: "하나", 10: "열", 12: "열둘", 20: "스물", 21: "스물하나", 99: "아흔아홉",
             100: "백", 101: "백일"},
        ),
    ],
)  # fmt: skip
def test_partition_docx_renders_east_asian_number_formats(
    tmp_path, num_fmt: str, labels_by_number: dict[int, str]
):
    # -- each number is the start of a list of its own --
    numbers = list(enumerate(labels_by_number))
    numbering_xml = (
        f"<w:numbering {_W_NS}>"
        + "".join(
            f'<w:abstractNum w:abstractNumId="{i}">'
            + _lvl_xml(0, num_fmt, "%1.", start=number)
            + "</w:abstractNum>"
            for i, number in numbers
        )
        + "".join(
            f'<w:num w:numId="{i + 1}"><w:abstractNumId w:val="{i}"/></w:num>' for i, _ in numbers
        )
        + "</w:numbering>"
    )
    path = _numbered_docx(
        tmp_path,
        [("item", i + 1, 0) for i, _ in numbers],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [f"{label}. item" for label in labels_by_number.values()]


def test_partition_docx_renders_east_asian_numbers_inside_a_label(tmp_path):
    numbering_xml = _single_definition_numbering(
        _lvl_xml(0, "koreanCounting", "제%1조", start=10),
        _lvl_xml(1, "chineseCounting", "\uff08%2\uff09"),
    )
    path = _numbered_docx(
        tmp_path,
        [("목적", 1, 0), ("정의", 1, 0), ("갑", 1, 1), ("을", 1, 1)],
        numbering_xml=numbering_xml,
    )

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        "제십조 목적", "제십일조 정의", "\uff08一\uff09 갑", "\uff08二\uff09 을"
    ]  # fmt: skip


@pytest.mark.parametrize(("num_fmt", "number"), [("koreanCounting", 10000), ("koreanLegal", 0)])
def test_partition_docx_leaves_out_a_korean_number_it_has_no_rule_for(
    tmp_path, num_fmt: str, number: int
):
    numbering_xml = _single_definition_numbering(_lvl_xml(0, num_fmt, "%1.", start=number))
    path = _numbered_docx(tmp_path, [("one", 1, 0)], numbering_xml=numbering_xml)

    assert [e.text for e in partition_docx(path)] == ["one"]


def test_partition_docx_falls_back_to_plain_text_for_a_number_format_it_cannot_render(tmp_path):
    numbering_xml = _single_definition_numbering(_lvl_xml(0, "thaiLetters", "%1"))
    path = _numbered_docx(tmp_path, [("one", 1, 0), ("two", 1, 0)], numbering_xml=numbering_xml)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["one", "two"]


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_docx_from_filename_prefers_metadata_filename_when_provided():
    elements = partition_docx(example_doc_path("simple.docx"), metadata_filename="test")
    assert all(element.metadata.filename == "test" for element in elements)


def test_partition_docx_from_file_prefers_metadata_filename_when_provided():
    with open(example_doc_path("simple.docx"), "rb") as f:
        elements = partition_docx(file=f, metadata_filename="test")
    assert all(element.metadata.filename == "test" for element in elements)


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_docx_from_file_path_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.docx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_docx(example_doc_path("fake.docx"))

    assert elements[0].metadata.last_modified == filesystem_last_modified


def test_partition_docx_from_file_gets_last_modified_None():
    with open(example_doc_path("simple.docx"), "rb") as f:
        elements = partition_docx(file=f)

    assert elements[0].metadata.last_modified is None


def test_partition_docx_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2023-11-01T14:13:07"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.docx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_docx(
        example_doc_path("fake.docx"), metadata_last_modified=metadata_last_modified
    )

    assert elements[0].metadata.last_modified == metadata_last_modified


def test_partition_docx_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("simple.docx"), "rb") as f:
        elements = partition_docx(file=f, metadata_last_modified=metadata_last_modified)

    assert elements[0].metadata.last_modified == metadata_last_modified


# ------------------------------------------------------------------------------------------------


def test_get_emphasized_texts_from_paragraph(
    opts_args: dict[str, Any], expected_emphasized_texts: list[dict[str, str]]
):
    opts_args["file_path"] = example_doc_path("fake-doc-emphasized-text.docx")
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)

    paragraph = partitioner._document.paragraphs[1]
    emphasized_texts = list(partitioner._iter_paragraph_emphasis(paragraph))
    assert paragraph.text == "I am a bold italic bold-italic text."
    assert emphasized_texts == expected_emphasized_texts

    paragraph = partitioner._document.paragraphs[2]
    emphasized_texts = list(partitioner._iter_paragraph_emphasis(paragraph))
    assert paragraph.text == ""
    assert emphasized_texts == []

    paragraph = partitioner._document.paragraphs[3]
    emphasized_texts = list(partitioner._iter_paragraph_emphasis(paragraph))
    assert paragraph.text == "I am a normal text."
    assert emphasized_texts == []


def test_iter_table_emphasis(
    opts_args: dict[str, Any], expected_emphasized_texts: list[dict[str, str]]
):
    opts_args["file_path"] = example_doc_path("fake-doc-emphasized-text.docx")
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)
    table = partitioner._document.tables[0]

    emphasized_texts = list(partitioner._iter_table_emphasis(table))

    assert emphasized_texts == expected_emphasized_texts


def test_table_emphasis(
    opts_args: dict[str, Any],
    expected_emphasized_text_contents: list[str],
    expected_emphasized_text_tags: list[str],
):
    opts_args["file_path"] = example_doc_path("fake-doc-emphasized-text.docx")
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)
    table = partitioner._document.tables[0]

    emphasized_text_contents, emphasized_text_tags = partitioner._table_emphasis(table)

    assert emphasized_text_contents == expected_emphasized_text_contents
    assert emphasized_text_tags == expected_emphasized_text_tags


# -- layout-grid limit ---------------------------------------------------------------------------


def _write_docx_with_spanned_tables(
    tmp_path: pathlib.Path, *, n_tables: int, grid_span: int, grid_before: int = 0
) -> str:
    """Write a DOCX with `n_tables` 2-row tables, the second cell of each row bold and spanning
    `grid_span` layout-grid positions, each row starting `grid_before` positions late."""
    document = docx.Document()
    for t in range(n_tables):
        table = document.add_table(rows=2, cols=2)
        for r, row in enumerate(table.rows):
            row.cells[0].text = f"t{t}r{r}"
            row.cells[1].paragraphs[0].add_run(f"bold{t}{r}").bold = True
            tr = row._tr
            if grid_before:
                tr.get_or_add_trPr().append(
                    parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="{grid_before}"/>')
                )
            tr.tc_lst[1].get_or_add_tcPr().append(
                parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="{grid_span}"/>')
            )
    file_path = str(tmp_path / "spanned.docx")
    document.save(file_path)
    return file_path


@pytest.mark.parametrize(
    ("grid_span", "grid_before"),
    [
        (10_000_000, 0),
        (1, 10_000_000),
        # -- a negative count expands to nothing and must not cancel the positive span --
        (10_000_000, -10_000_000),
    ],
)
def test_partition_docx_omits_html_for_a_table_whose_grid_is_too_large(
    grid_span: int, grid_before: int, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DOCX_TABLE_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- 2 rows declaring 10M grid-positions each, from a file of a few dozen KB --
    file_path = _write_docx_with_spanned_tables(
        tmp_path, n_tables=1, grid_span=grid_span, grid_before=grid_before
    )

    (table,) = partition_docx(file_path)

    assert isinstance(table, Table)
    assert table.text == "t0r0 bold00 t0r1 bold01"
    assert table.metadata.text_as_html is None
    assert table.metadata.emphasized_text_contents == ["bold00", "bold01"]


def test_partition_docx_limits_grid_cells_summed_across_tables(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    # -- each table spans 2 rows x (1 + 50) = 102 grid positions --
    file_path = _write_docx_with_spanned_tables(tmp_path, n_tables=2, grid_span=50)
    monkeypatch.setenv("DOCX_TABLE_MAX_CELLS", "203")

    first, second = partition_docx(file_path)

    assert first.metadata.text_as_html is not None
    assert 'colspan="50"' in first.metadata.text_as_html
    assert second.metadata.text_as_html is None
    assert second.text == "t1r0 bold10 t1r1 bold11"


def test_partition_docx_reads_a_spanned_cell_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DOCX_TABLE_MAX_CELLS", raising=False)
    file_path = _write_docx_with_spanned_tables(tmp_path, n_tables=1, grid_span=1000)

    (table,) = partition_docx(file_path)

    assert table.metadata.text_as_html == (
        "<table>"
        '<tr><td>t0r0</td><td colspan="1000">bold00</td></tr>'
        '<tr><td>t0r1</td><td colspan="1000">bold01</td></tr>'
        "</table>"
    )
    # -- emphasis is reported once per cell, not once per grid-position it spans --
    assert table.metadata.emphasized_text_contents == ["bold00", "bold01"]
    assert table.metadata.emphasized_text_tags == ["b", "b"]


@pytest.mark.parametrize("grid_span_xml", ['<w:gridSpan {ns} w:val="bad"/>', "<w:gridSpan {ns}/>"])
def test_partition_docx_keeps_the_text_of_a_table_with_an_invalid_grid_span(
    grid_span_xml: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    # -- the second table spans 2 rows x (1 + 50) = 102 grid positions --
    file_path = _write_docx_with_spanned_tables(tmp_path, n_tables=2, grid_span=50)
    document = docx.Document(file_path)
    bad_tc = document.tables[0].rows[0]._tr.tc_lst[1]
    bad_tc.tcPr.remove(bad_tc.tcPr.find(qn("w:gridSpan")))
    bad_tc.tcPr.append(parse_xml(grid_span_xml.format(ns=nsdecls("w"))))
    document.save(file_path)
    # -- the table with the invalid span uses none of the budget --
    monkeypatch.setenv("DOCX_TABLE_MAX_CELLS", "102")

    first, second = partition_docx(file_path)

    assert first.text == "t0r0 bold00 t0r1 bold01"
    assert first.metadata.text_as_html is None
    assert second.metadata.text_as_html is not None
    assert 'colspan="50"' in second.metadata.text_as_html


@pytest.mark.parametrize("infer_table_structure", [True, False])
@pytest.mark.parametrize("tag", ["b", "i"])
def test_partition_docx_skips_table_emphasis_whose_formatting_cannot_be_read(
    tag: str, infer_table_structure: bool, tmp_path: pathlib.Path
):
    document = docx.Document()
    table = document.add_table(rows=1, cols=2)
    bad_run = table.cell(0, 0).paragraphs[0].add_run("unreadable")
    bad_run._r.get_or_add_rPr().append(parse_xml(f'<w:{tag} {nsdecls("w")} w:val="bad"/>'))
    table.cell(0, 1).paragraphs[0].add_run("readable").bold = True
    document.add_paragraph("after the table")
    file_path = str(tmp_path / "bad-emphasis.docx")
    document.save(file_path)

    elements = partition_docx(file_path, infer_table_structure=infer_table_structure)

    assert [e.text for e in elements] == ["unreadable readable", "after the table"]
    assert elements[0].metadata.emphasized_text_contents == ["readable"]
    assert elements[0].metadata.emphasized_text_tags == ["b"]


def test_partition_docx_reports_emphasis_of_a_vertically_merged_cell_once(tmp_path: pathlib.Path):
    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    merged = table.cell(0, 0).merge(table.cell(2, 0))
    merged.paragraphs[0].add_run("merged").bold = True
    for r in range(3):
        table.cell(r, 1).text = f"r{r}"
    file_path = str(tmp_path / "vmerge.docx")
    document.save(file_path)

    (table_element,) = partition_docx(file_path)

    assert table_element.metadata.emphasized_text_contents == ["merged"]
    assert 'rowspan="3"' in (table_element.metadata.text_as_html or "")


def test_partition_docx_does_not_expand_a_large_span_in_a_nested_table(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DOCX_TABLE_MAX_CELLS", raising=False)
    document = docx.Document()
    outer = document.add_table(rows=1, cols=1)
    outer.cell(0, 0).text = "outer"
    nested = outer.cell(0, 0).add_table(rows=1, cols=2)
    nested.cell(0, 0).text = "nested"
    nested.cell(0, 1).text = "wide"
    nested.rows[0]._tr.tc_lst[1].get_or_add_tcPr().append(
        parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="10000000"/>')
    )
    file_path = str(tmp_path / "nested.docx")
    document.save(file_path)

    (table_element,) = partition_docx(file_path)

    assert table_element.text == "outer nested wide"
    assert "nested wide" in (table_element.metadata.text_as_html or "")


def test_partition_docx_grabs_emphasized_texts(
    expected_emphasized_text_contents: list[str],
    expected_emphasized_text_tags: list[str],
):
    elements = partition_docx(example_doc_path("fake-doc-emphasized-text.docx"))

    assert isinstance(elements[0], Table)
    assert elements[0].metadata.emphasized_text_contents == expected_emphasized_text_contents
    assert elements[0].metadata.emphasized_text_tags == expected_emphasized_text_tags

    assert elements[1] == NarrativeText("I am a bold italic bold-italic text.")
    assert elements[1].metadata.emphasized_text_contents == expected_emphasized_text_contents
    assert elements[1].metadata.emphasized_text_tags == expected_emphasized_text_tags

    assert elements[2] == NarrativeText("I am a normal text.")
    assert elements[2].metadata.emphasized_text_contents is None
    assert elements[2].metadata.emphasized_text_tags is None


def test_partition_docx_with_json(mock_document_file_path: str):
    elements = partition_docx(mock_document_file_path)
    assert_round_trips_through_JSON(elements)


def test_parse_category_depth_by_style(opts_args: dict[str, Any]):
    opts_args["file_path"] = example_doc_path("category-level.docx")
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)

    # Category depths are 0-indexed and relative to the category type
    # Title, list item, bullet, narrative text, etc.
    test_cases = [
        (0, "Call me Ishmael."),
        (0, "A Heading 1"),
        (0, "Whenever I find myself growing grim"),
        (0, "A top level list item"),
        (1, "Next level"),
        (1, "Same"),
        (0, "Second top-level list item"),
        (0, "whenever I find myself involuntarily"),
        (0, ""),  # Empty paragraph
        (1, "A Heading 2"),
        (0, "This is my substitute for pistol and ball"),
        (0, "Another Heading 1"),
        (0, "There now is your insular city"),
    ]

    paragraphs = partitioner._document.paragraphs
    for idx, (depth, text) in enumerate(test_cases):
        paragraph = paragraphs[idx]
        actual_depth = partitioner._parse_category_depth_by_style(paragraph)
        assert text in paragraph.text, f"paragraph[{[idx]}].text does not contain {text}"
        assert actual_depth == depth, (
            f"expected paragraph[{idx}] to have depth=={depth}, got {actual_depth}"
        )


def test_parse_category_depth_by_style_name(opts_args: dict[str, Any]):
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)
    test_cases = [
        (0, "Heading 1"),
        (1, "Heading 2"),
        (2, "Heading 3"),
        (1, "Subtitle"),
        (0, "List"),
        (1, "List 2"),
        (2, "List 3"),
        (0, "List Bullet"),
        (1, "List Bullet 2"),
        (2, "List Bullet 3"),
        (0, "List Number"),
        (1, "List Number 2"),
        (2, "List Number 3"),
    ]

    for idx, (depth, text) in enumerate(test_cases):
        assert partitioner._parse_category_depth_by_style_name(text) == depth, (
            f"test case {test_cases[idx]} failed"
        )


def test_parse_category_depth_by_style_ilvl(opts_args: dict[str, Any]):
    opts = DocxPartitionerOptions(**opts_args)
    partitioner = _DocxPartitioner(opts)
    assert partitioner._parse_category_depth_by_style_ilvl() == 0


def test_add_chunking_strategy_on_partition_docx_default_args():
    chunk_elements = partition_docx(
        example_doc_path("handbook-1p.docx"), chunking_strategy="by_title"
    )
    elements = partition_docx(example_doc_path("handbook-1p.docx"))
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_add_chunking_strategy_on_partition_docx():
    docx_path = example_doc_path("fake-doc-emphasized-text.docx")

    chunk_elements = partition_docx(
        docx_path, chunking_strategy="by_title", max_characters=9, combine_text_under_n_chars=5
    )
    elements = partition_docx(docx_path)
    chunks = chunk_by_title(elements, max_characters=9, combine_text_under_n_chars=5)

    assert chunk_elements == chunks
    assert elements != chunk_elements
    for chunk in chunks:
        assert isinstance(chunk, (CompositeElement, TableChunk))
        assert len(chunk.text) <= 9


# -- language behaviors --------------------------------------------------------------------------


def test_partition_docx_element_metadata_has_languages():
    filename = example_doc_path("handbook-1p.docx")
    elements = partition_docx(filename=filename)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_docx_respects_detect_language_per_element():
    filename = example_doc_path("language-docs/eng_spa_mult.docx")
    elements = partition_docx(filename=filename, detect_language_per_element=True)
    langs = [element.metadata.languages for element in elements]
    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]


def test_partition_docx_respects_languages_arg():
    filename = example_doc_path("handbook-1p.docx")
    elements = partition_docx(filename=filename, languages=["deu"])
    assert elements[0].metadata.languages == ["deu"]


def test_partition_docx_raises_TypeError_for_invalid_languages():
    with pytest.raises(TypeError):
        filename = example_doc_path("handbook-1p.docx")
        partition_docx(filename=filename, languages="eng")


def test_partition_docx_classifies_non_english_paragraph_as_narrative_text(tmp_path):
    """Non-English narrative text is NarrativeText when `languages` is specified."""
    document = docx.Document()
    document.add_paragraph("Dette er et eksempel på en kort sætning.")
    file_path = tmp_path / "danish.docx"
    document.save(str(file_path))

    elements = partition_docx(filename=str(file_path), languages=["dan"])

    assert isinstance(elements[0], NarrativeText)


@pytest.mark.parametrize("partitioner", [partition, partition_docx])
def test_disabled_language_detection_does_not_change_the_element_types(
    partitioner: Callable[..., list[Element]],
):
    texts = [
        "Der Bericht wurde gestern von unserem Team sorgfältig geprüft.",
        "Наши сотрудники работают в этом офисе уже много лет подряд.",
    ]
    document = docx.Document()
    for text in texts:
        document.add_paragraph(text)
    file = io.BytesIO()
    document.save(file)

    elements = partitioner(file=file, languages=[""])

    assert [(type(e), e.text) for e in elements] == [(NarrativeText, text) for text in texts]
    assert all(e.metadata.languages is None for e in elements)


def test_partition_docx_detects_languages_for_element_classification(tmp_path):
    """Element classification uses detected document languages when `languages` is omitted."""
    document = docx.Document()
    document.add_paragraph("Dette er et eksempel på en kort sætning.")
    file_path = tmp_path / "danish.docx"
    document.save(str(file_path))

    elements = partition_docx(filename=str(file_path))

    assert isinstance(elements[0], NarrativeText)


@pytest.mark.parametrize(
    "runs",
    [["regional sales data overview"], ["regional sales data over", "view"]],
)
def test_partition_docx_classification_does_not_depend_on_run_layout(runs: list[str]):
    """A word split across formatting runs is one word for language detection."""
    document = docx.Document()
    paragraph = document.add_paragraph()
    for text in runs:
        paragraph.add_run(text)
    file = io.BytesIO()
    document.save(file)

    (element,) = partition_docx(file=file)

    assert element.text == "regional sales data overview"
    assert element.metadata.languages == ["eng"]
    assert type(element) is Text


@pytest.mark.parametrize(
    ("languages", "fallback_languages", "expected_languages", "expected_type"),
    [
        (None, ["fra"], ["fra"], NarrativeText),
        (None, None, None, Text),
        (["eng"], ["fra"], ["eng"], Text),
        (["fra"], ["eng"], ["fra"], NarrativeText),
    ],
)
def test_partition_docx_applies_language_fallback_to_element_classification(
    languages: list[str] | None,
    fallback_languages: list[str] | None,
    expected_languages: list[str] | None,
    expected_type: type[Text],
):
    """Classification and `metadata.languages` pass the same text to `language_fallback`."""
    document = docx.Document()
    document.add_paragraph("annual report for shareholders")
    document.add_paragraph(" ")
    fallback = {"annual report for shareholders": fallback_languages}.get
    file = io.BytesIO()
    document.save(file)

    (element,) = partition_docx(file=file, languages=languages, language_fallback=fallback)

    assert element.metadata.languages == expected_languages
    assert type(element) is expected_type


def test_document_text_reads_table_and_text_box_paragraphs_once(opts_args: dict[str, Any]):
    """The detection text has each table and text-box paragraph once, with words kept whole."""
    document = docx.Document()
    document.add_paragraph("body")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "cell"
    runs = "<w:r><w:t>bo</w:t></w:r><w:r><w:t>x</w:t></w:r>"
    box = f"<w:txbxContent><w:p>{runs}</w:p></w:txbxContent>"
    document.add_paragraph("anchor").add_run()._r.append(
        parse_xml(
            f"<mc:AlternateContent {nsdecls('w', 'wp')}"
            ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            f'<mc:Choice Requires="wps"><w:drawing><wp:anchor>{box}</wp:anchor></w:drawing>'
            f"</mc:Choice><mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent>"
        )
    )
    file = io.BytesIO()
    document.save(file)
    opts_args["file"] = file

    assert DocxPartitionerOptions(**opts_args)._document_text == "body cell anchor box"


@pytest.mark.parametrize("placement", ["inline", "anchor"])
def test_document_text_reads_box_table_cells_and_cell_shapes_once(
    opts_args: dict[str, Any], placement: str
):
    """Language-detection text includes text-box table cells and cell shapes once each."""
    document = docx.Document()
    inline_shape = _drawingml_text_box_xml(_box_paragraph_xml(" InlineShape"), "inline")
    floating_shape = _text_box_xml(_box_paragraph_xml(" FloatShape"), "anchor")
    vml_shape = _vml_text_box_xml(_box_paragraph_xml(" VmlShape"))
    nested_tbl = _table_xml(_box_paragraph_xml("NestedCell"))
    table_xml = (
        "<w:tbl><w:tr>"
        f"<w:tc>{_box_paragraph_xml('BoxCellOne', shape_xml=inline_shape)}</w:tc>"
        f"<w:tc>{_box_paragraph_xml('BoxCellTwo', shape_xml=floating_shape + vml_shape)}"
        f"{nested_tbl}</w:tc>"
        "</w:tr></w:tbl>"
    )
    box_content = _box_paragraph_xml("BoxPara") + table_xml
    _add_shape_run(document.add_paragraph("Anchor"), _text_box_xml(box_content, placement))
    file = io.BytesIO()
    document.save(file)
    opts_args["file"] = file

    document_text = DocxPartitionerOptions(**opts_args)._document_text

    assert document_text == (
        "Anchor BoxPara BoxCellOne InlineShape BoxCellTwo  FloatShape  VmlShape NestedCell"
    )


def test_box_table_in_body_table_cell_is_not_leaked_into_cell_or_document_text(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "OuterCell"
    box_content = _box_paragraph_xml("BoxNote") + _table_xml(_box_paragraph_xml("HiddenBoxCell"))
    _add_shape_run(cell_p, _drawingml_text_box_xml(box_content))
    path = str(tmp_path / "box-table-in-body-cell.docx")
    document.save(path)

    elements = partition_docx(path)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "OuterCell BoxNote"
    assert elements[0].metadata.text_as_html == "<table><tr><td>OuterCell BoxNote</td></tr></table>"
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=True,
        )._document_text
        == "OuterCell BoxNote"
    )


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_inline_box_table_text_is_preserved_once_in_body_table_cell(
    tmp_path: pathlib.Path, infer_table_structure: bool
):
    document = docx.Document()
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "OuterCell"
    box_content = _box_paragraph_xml("BoxNote") + _table_xml(_box_paragraph_xml("InlineBoxCell"))
    _add_shape_run(cell_p, _drawingml_text_box_xml(box_content, "inline"))
    path = str(tmp_path / "inline-box-table-in-body-cell.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "OuterCell BoxNote InlineBoxCell"
    expected_html = (
        "<table><tr><td>OuterCell BoxNote InlineBoxCell</td></tr></table>"
        if infer_table_structure
        else None
    )
    assert elements[0].metadata.text_as_html == expected_html
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == "OuterCellBoxNoteInlineBoxCell"
    )


def test_inline_box_table_text_is_preserved_once_in_header_and_footer(tmp_path: pathlib.Path):
    document = docx.Document()
    header_p = document.sections[0].header.paragraphs[0]
    header_p.text = "Hdr"
    _add_shape_run(
        header_p,
        _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("HdrCell")), "inline"),
    )
    footer_p = document.sections[0].footer.paragraphs[0]
    footer_p.text = "Ftr"
    _add_shape_run(
        footer_p,
        _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("FtrCell")), "inline"),
    )
    document.add_paragraph("Body.")
    path = str(tmp_path / "inline-box-table-header-footer.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Header, "Hdr HdrCell"),
        (Text, "Body."),
        (Footer, "Ftr FtrCell"),
    ]


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_inline_box_table_text_is_preserved_once_in_nested_boxes_and_box_table_cells(
    tmp_path: pathlib.Path, infer_table_structure: bool
):
    document = docx.Document()
    # -- 1. Body table cell -> floating box -> inline box table --
    body_cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    body_cell_p.text = "OuterCell"
    nested_inline = _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("NestedCell")), "inline")
    _add_shape_run(
        body_cell_p,
        _drawingml_text_box_xml(_box_paragraph_xml("FloatNote", shape_xml=nested_inline)),
    )
    # -- 2. Body anchor -> box table -> cell -> inline box table --
    inner_inline = _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("InnerBoxCell")), "inline")
    box_table = _table_xml(_box_paragraph_xml("BoxCell", shape_xml=inner_inline))
    _add_shape_run(document.add_paragraph("Anchor."), _drawingml_text_box_xml(box_table))
    path = str(tmp_path / "nested-inline-box-tables.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert [(type(e), e.text) for e in elements] == [
        (Table, "OuterCell FloatNote NestedCell"),
        (Text, "Anchor."),
        (Table, "BoxCell InnerBoxCell"),
    ]
    if infer_table_structure:
        assert (
            elements[0].metadata.text_as_html
            == "<table><tr><td>OuterCell FloatNote NestedCell</td></tr></table>"
        )
        assert (
            elements[2].metadata.text_as_html
            == "<table><tr><td>BoxCell InnerBoxCell</td></tr></table>"
        )
    else:
        assert elements[0].metadata.text_as_html is None
        assert elements[2].metadata.text_as_html is None
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == "OuterCell FloatNoteNestedCell Anchor. BoxCellInnerBoxCell"
    )


def test_inline_box_table_in_body_table_cell_respects_alternate_and_deleted_branches(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "Outer"
    choice_box = _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("ChoiceCell")), "inline")
    fallback_box = _vml_text_box_xml(_table_xml(_box_paragraph_xml("FallbackCell")))
    _add_shape_run(
        cell_p,
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"{choice_box}</mc:Choice><mc:Fallback>{fallback_box}</mc:Fallback></mc:AlternateContent>",
    )
    deleted_box = _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("DeletedWhole")), "inline")
    cell_p._p.append(parse_xml(f"<w:del {_SHAPE_NS}><w:r>{deleted_box}</w:r></w:del>"))
    mixed_cell_p = (
        "<w:p><w:r><w:t>KeptCell</w:t></w:r><w:del><w:r><w:t>DeletedRun</w:t></w:r></w:del></w:p>"
    )
    _add_shape_run(cell_p, _drawingml_text_box_xml(_table_xml(mixed_cell_p), "inline"))
    path = str(tmp_path / "inline-box-table-alternate-deleted.docx")
    document.save(path)

    elements = partition_docx(path)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "Outer ChoiceCell KeptCell"
    assert (
        elements[0].metadata.text_as_html
        == "<table><tr><td>Outer ChoiceCell KeptCell</td></tr></table>"
    )
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=True,
        )._document_text
        == "OuterChoiceCellKeptCell"
    )


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_inline_shape_inside_floating_box_table_in_body_cell_is_preserved_once(
    tmp_path: pathlib.Path, infer_table_structure: bool
):
    document = docx.Document()
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "OuterCell"
    inline_shape = _drawingml_text_box_xml(_box_paragraph_xml("CellInline"), "inline")
    float_box_content = _box_paragraph_xml("BoxNote") + _table_xml(
        _box_paragraph_xml("HiddenFloatCell", shape_xml=inline_shape)
    )
    _add_shape_run(cell_p, _drawingml_text_box_xml(float_box_content))
    path = str(tmp_path / "inline-in-floating-box-table-body-cell.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "OuterCell CellInline BoxNote"
    expected_html = (
        "<table><tr><td>OuterCell CellInline BoxNote</td></tr></table>"
        if infer_table_structure
        else None
    )
    assert elements[0].metadata.text_as_html == expected_html
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == "OuterCellCellInline BoxNote"
    )


def test_inline_shape_inside_floating_box_table_in_header_and_footer_is_preserved_once(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    header_p = document.sections[0].header.paragraphs[0]
    header_p.text = "Hdr"
    hdr_inline = _drawingml_text_box_xml(_box_paragraph_xml("HdrInline"), "inline")
    _add_shape_run(
        header_p,
        _drawingml_text_box_xml(
            _box_paragraph_xml("HdrNote")
            + _table_xml(_box_paragraph_xml("HiddenHdrCell", shape_xml=hdr_inline))
        ),
    )
    footer_p = document.sections[0].footer.paragraphs[0]
    footer_p.text = "Ftr"
    ftr_inline = _drawingml_text_box_xml(_box_paragraph_xml("FtrInline"), "inline")
    _add_shape_run(
        footer_p,
        _drawingml_text_box_xml(
            _box_paragraph_xml("FtrNote")
            + _table_xml(_box_paragraph_xml("HiddenFtrCell", shape_xml=ftr_inline))
        ),
    )
    document.add_paragraph("Body.")
    path = str(tmp_path / "inline-in-floating-box-table-header-footer.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Header, "Hdr HdrInline\nHdrNote"),
        (Text, "Body."),
        (Footer, "Ftr FtrInline\nFtrNote"),
    ]


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_inline_shape_inside_floating_box_table_in_nested_box_table_cell_is_preserved_once(
    tmp_path: pathlib.Path, infer_table_structure: bool
):
    document = docx.Document()
    nested_inline = _drawingml_text_box_xml(_box_paragraph_xml("NestedInline"), "inline")
    inner_float_box = _drawingml_text_box_xml(
        _box_paragraph_xml("InnerNote")
        + _table_xml(_box_paragraph_xml("HiddenNestedCell", shape_xml=nested_inline))
    )
    outer_box_table = _table_xml(_box_paragraph_xml("BoxCell", shape_xml=inner_float_box))
    _add_shape_run(document.add_paragraph("Anchor."), _drawingml_text_box_xml(outer_box_table))
    path = str(tmp_path / "inline-in-floating-box-table-nested-box-cell.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert [(type(e), e.text) for e in elements] == [
        (Text, "Anchor."),
        (Table, "BoxCell NestedInline InnerNote"),
    ]
    expected_html = (
        "<table><tr><td>BoxCell NestedInline InnerNote</td></tr></table>"
        if infer_table_structure
        else None
    )
    assert elements[1].metadata.text_as_html == expected_html
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == "Anchor. BoxCellNestedInline InnerNote"
    )


def _inline_box_with_nested_alternate(nested_alternate_xml: str, label: str = "Box") -> str:
    """Paragraph-only inline DrawingML text box whose paragraph embeds `nested_alternate_xml`."""
    return _drawingml_text_box_xml(
        _box_paragraph_xml(label, shape_xml=nested_alternate_xml), "inline"
    )


def _nested_alternate_case(case: str) -> tuple[str, str]:
    if case == "fallback_only":
        return (
            '<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing/></mc:Choice>'
            f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('Legacy'))}</mc:Fallback>"
            "</mc:AlternateContent>",
            "Legacy",
        )
    assert case == "choice_and_fallback"
    return (
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"{_drawingml_text_box_xml(_box_paragraph_xml('Modern'))}</mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('Modern'))}</mc:Fallback>"
        "</mc:AlternateContent>",
        "Modern",
    )


@pytest.mark.parametrize("case", ["fallback_only", "choice_and_fallback"])
def test_paragraph_only_inline_shape_nested_alternate_in_body_header_footer(
    tmp_path: pathlib.Path, case: str
):
    nested_alternate_xml, expected_nested = _nested_alternate_case(case)
    document = docx.Document()
    header_p = document.sections[0].header.paragraphs[0]
    header_p.text = "Hdr"
    _add_shape_run(header_p, _inline_box_with_nested_alternate(nested_alternate_xml, "HBox"))
    body_p = document.add_paragraph("Body ")
    _add_shape_run(body_p, _inline_box_with_nested_alternate(nested_alternate_xml, "BBox "))
    footer_p = document.sections[0].footer.paragraphs[0]
    footer_p.text = "Ftr"
    _add_shape_run(footer_p, _inline_box_with_nested_alternate(nested_alternate_xml, "FBox"))
    path = str(tmp_path / "inline-nested-alternate-body-hdr-ftr.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Header, f"Hdr HBox {expected_nested}"),
        (Text, f"Body BBox {expected_nested}"),
        (Footer, f"Ftr FBox {expected_nested}"),
    ]
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=True,
        )._document_text
        == f"Body BBox {expected_nested}"
    )


@pytest.mark.parametrize("infer_table_structure", [True, False])
@pytest.mark.parametrize("case", ["fallback_only", "choice_and_fallback"])
def test_paragraph_only_inline_shape_nested_alternate_in_table_cell(
    tmp_path: pathlib.Path,
    infer_table_structure: bool,
    case: str,
):
    nested_alternate_xml, expected_nested = _nested_alternate_case(case)
    document = docx.Document()
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "Cell"
    _add_shape_run(cell_p, _inline_box_with_nested_alternate(nested_alternate_xml, "CBox"))
    path = str(tmp_path / "inline-nested-alternate-cell.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == f"Cell CBox {expected_nested}"
    expected_html = (
        f"<table><tr><td>Cell CBox {expected_nested}</td></tr></table>"
        if infer_table_structure
        else None
    )
    assert elements[0].metadata.text_as_html == expected_html
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == f"CellCBox{expected_nested}"
    )


@pytest.mark.parametrize("removed_tag", ["del", "moveFrom"])
def test_paragraph_only_inline_shape_alternate_handles_deleted_choices_and_nested_alternates(
    tmp_path: pathlib.Path, removed_tag: str
):
    document = docx.Document()

    # 1. Deleted Choice falls back to live VML Fallback.
    deleted_choice = (
        f'<mc:AlternateContent><mc:Choice Requires="wps"><w:{removed_tag}>'
        f"{_drawingml_text_box_xml(_box_paragraph_xml('Deleted'))}</w:{removed_tag}></mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('FallbackAfterDel'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p1 = document.add_paragraph("P1 ")
    _add_shape_run(p1, _inline_box_with_nested_alternate(deleted_choice, "B1 "))

    # 2. Deleted first Choice selects second live Choice without duplicating Fallback.
    deleted_first_choice = (
        f'<mc:AlternateContent><mc:Choice Requires="wpg"><w:{removed_tag}>'
        f"{_drawingml_text_box_xml(_box_paragraph_xml('Deleted'))}</w:{removed_tag}></mc:Choice>"
        f'<mc:Choice Requires="wps">{_drawingml_text_box_xml(_box_paragraph_xml("SecondChoice"))}'
        "</mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('UnusedFallback'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p2 = document.add_paragraph("P2 ")
    _add_shape_run(p2, _inline_box_with_nested_alternate(deleted_first_choice, "B2 "))

    # 3. Nested Choice+Fallback inside an outer Fallback selects only the inner Choice.
    inner_pair = (
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"{_drawingml_text_box_xml(_box_paragraph_xml('InnerModern'))}</mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('InnerModern'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    nested_in_fallback = (
        '<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing/></mc:Choice>'
        "<mc:Fallback>"
        f"{_vml_text_box_xml(_box_paragraph_xml('OuterFB ', shape_xml=inner_pair))}"
        "</mc:Fallback></mc:AlternateContent>"
    )
    p3 = document.add_paragraph("P3 ")
    _add_shape_run(p3, _inline_box_with_nested_alternate(nested_in_fallback, "B3 "))

    # 4. Outer Choice whose nested AlternateContent resolves via inner Fallback does not also emit
    #    the outer Fallback.
    inner_fallback_only = (
        '<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing/></mc:Choice>'
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('InnerLegacy'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    nested_in_choice = (
        f'<mc:AlternateContent><mc:Choice Requires="wpg">{inner_fallback_only}</mc:Choice>'
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('OuterLegacy'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p4 = document.add_paragraph("P4 ")
    _add_shape_run(p4, _inline_box_with_nested_alternate(nested_in_choice, "B4 "))

    # 5. Outer Choice whose nested AlternateContent only has a deleted Choice falls back to outer
    #    Fallback.
    inner_deleted_only = (
        f'<mc:AlternateContent><mc:Choice Requires="wps"><w:{removed_tag}>'
        f"{_drawingml_text_box_xml(_box_paragraph_xml('Gone'))}</w:{removed_tag}></mc:Choice>"
        "</mc:AlternateContent>"
    )
    nested_deleted_in_choice = (
        f'<mc:AlternateContent><mc:Choice Requires="wpg">{inner_deleted_only}</mc:Choice>'
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('RecoveredOuter'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p5 = document.add_paragraph("P5 ")
    _add_shape_run(p5, _inline_box_with_nested_alternate(nested_deleted_in_choice, "B5 "))

    # 6. Deleted visible run in Choice (without a box) falls back to live VML Fallback.
    deleted_run_choice = (
        f'<mc:AlternateContent><mc:Choice Requires="wps"><w:{removed_tag}>'
        "<w:r><w:t>DeletedRun</w:t></w:r>"
        f"</w:{removed_tag}></mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('FallbackAfterDelRun'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p6 = document.add_paragraph("P6 ")
    _add_shape_run(p6, _inline_box_with_nested_alternate(deleted_run_choice, "B6 "))

    path = str(tmp_path / f"inline-deleted-and-nested-alternates-{removed_tag}.docx")
    document.save(path)

    elements = partition_docx(path)

    expected = [
        "P1 B1 FallbackAfterDel",
        "P2 B2 SecondChoice",
        "P3 B3 OuterFB InnerModern",
        "P4 B4 InnerLegacy",
        "P5 B5 RecoveredOuter",
        "P6 B6 FallbackAfterDelRun",
    ]
    assert [e.text for e in elements] == expected
    assert DocxPartitionerOptions(
        file_path=path,
        file=None,
        include_page_breaks=True,
        infer_table_structure=True,
    )._document_text == " ".join(expected)


@pytest.mark.parametrize("infer_table_structure", [True, False])
@pytest.mark.parametrize(
    ("requires", "expected_nested"),
    [
        ("wps", "Modern"),
        ("unknown", "Legacy"),
    ],
)
def test_paragraph_only_inline_shape_choice_visible_run_vs_fallback_box(
    tmp_path: pathlib.Path,
    infer_table_structure: bool,
    requires: str,
    expected_nested: str,
):
    nested_alternate_xml = (
        f'<mc:AlternateContent><mc:Choice Requires="{requires}">'
        "<w:r><w:t>Modern</w:t></w:r></mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('Legacy'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    document = docx.Document()
    header_p = document.sections[0].header.paragraphs[0]
    header_p.text = "Hdr"
    _add_shape_run(header_p, _inline_box_with_nested_alternate(nested_alternate_xml, "HBox "))
    body_p = document.add_paragraph("Body ")
    _add_shape_run(body_p, _inline_box_with_nested_alternate(nested_alternate_xml, "BBox "))
    cell_p = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    cell_p.text = "Cell"
    _add_shape_run(cell_p, _inline_box_with_nested_alternate(nested_alternate_xml, "CBox "))
    footer_p = document.sections[0].footer.paragraphs[0]
    footer_p.text = "Ftr"
    _add_shape_run(footer_p, _inline_box_with_nested_alternate(nested_alternate_xml, "FBox "))
    path = str(tmp_path / f"inline-choice-run-vs-fallback-box-{requires}.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert [(type(e), e.text) for e in elements] == [
        (Header, f"Hdr HBox {expected_nested}"),
        (Text, f"Body BBox {expected_nested}"),
        (Table, f"Cell CBox {expected_nested}"),
        (Footer, f"Ftr FBox {expected_nested}"),
    ]
    expected_html = (
        f"<table><tr><td>Cell CBox {expected_nested}</td></tr></table>"
        if infer_table_structure
        else None
    )
    assert elements[2].metadata.text_as_html == expected_html
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=infer_table_structure,
        )._document_text
        == f"Body BBox {expected_nested} CellCBox {expected_nested}"
    )


# ------------------------------------------------------------------------------------------------


def test_partition_docx_includes_hyperlink_metadata():
    elements = partition_docx(example_doc_path("hlink-meta.docx"))

    # -- regular paragraph, no hyperlinks --
    element = elements[0]
    assert element.text == "One"
    metadata = element.metadata
    assert metadata.links is None
    assert metadata.link_texts is None
    assert metadata.link_urls is None

    # -- paragraph with "internal-jump" hyperlinks, no URL --
    element = elements[1]
    assert element.text == "Two with link to bookmark."
    metadata = element.metadata
    assert metadata.links is None
    assert metadata.link_texts is None
    assert metadata.link_urls is None

    # -- paragraph with external link, no fragment --
    element = elements[2]
    assert element.text == "Three with link to foo.com."
    metadata = element.metadata
    assert metadata.links == [
        {
            "start_index": 11,
            "text": "link to foo.com",
            "url": "https://foo.com",
        },
    ]
    assert metadata.link_texts == ["link to foo.com"]
    assert metadata.link_urls == ["https://foo.com"]

    # -- paragraph with external link that has query string --
    element = elements[3]
    assert element.text == "Four with link to foo.com searching for bar."
    metadata = element.metadata
    assert metadata.links == [
        {
            "start_index": 10,
            "text": "link to foo.com searching for bar",
            "url": "https://foo.com?q=bar",
        },
    ]
    assert metadata.link_texts == ["link to foo.com searching for bar"]
    assert metadata.link_urls == ["https://foo.com?q=bar"]

    # -- paragraph with external link with separate URI fragment --
    element = elements[4]
    assert element.text == "Five with link to foo.com introduction section."
    metadata = element.metadata
    assert metadata.links == [
        {
            "start_index": 10,
            "text": "link to foo.com introduction section",
            "url": "http://foo.com/#intro",
        },
    ]
    assert metadata.link_texts == ["link to foo.com introduction section"]
    assert metadata.link_urls == ["http://foo.com/#intro"]

    # -- paragraph with link to file on local filesystem --
    element = elements[7]
    assert element.text == "Eight with link to file."
    metadata = element.metadata
    assert metadata.links == [
        {
            "start_index": 11,
            "text": "link to file",
            "url": "court-exif.jpg",
        },
    ]
    assert metadata.link_texts == ["link to file"]
    assert metadata.link_urls == ["court-exif.jpg"]

    # -- regular paragraph, no hyperlinks, ensure no state is retained --
    element = elements[8]
    assert element.text == "Nine."
    metadata = element.metadata
    assert metadata.links is None
    assert metadata.link_texts is None
    assert metadata.link_urls is None


def test_partition_docx_assigns_deterministic_and_unique_element_ids():
    document_path = example_doc_path("duplicate-paragraphs.docx")

    ids = [element.id for element in partition_docx(document_path)]
    ids_2 = [element.id for element in partition_docx(document_path)]

    # -- ids match even though partitioned separately (deterministic on content) --
    assert ids == ids_2
    # -- ids are unique --
    assert len(ids) == len(set(ids))


# -- shape behaviors -----------------------------------------------------------------------------


def test_it_considers_text_inside_shapes():
    # -- <bracketed> text is written inside shapes. The text of an inline shape is part of the
    # -- paragraph it is in --
    partitioned_doc = partition_docx(example_doc_path("docx-shapes.docx"))
    assert [element.text for element in partitioned_doc] == [
        "Paragraph with single <inline-image> within.",
        "Paragraph with <inline-image1> and <inline-image2> within.",
        "Paragraph with floating shape attached.",
        # -- the paragraph of a floating shape follows the paragraph the shape is anchored in --
        "<floating-shape>",
    ]


_SHAPE_NS = (
    f"{_W_NS}"
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
    ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
    ' xmlns:v="urn:schemas-microsoft-com:vml"'
)


def _box_paragraph_xml(text: str, num_id: int | None = None, shape_xml: str = "") -> str:
    """XML of a `w:p` holding `text`, then a run holding `shape_xml` when that is not empty.

    The paragraph is numbered at level 0 of `num_id` when one is given.
    """
    num_pr = (
        ""
        if num_id is None
        else f'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num_id}"/></w:numPr></w:pPr>'
    )
    shape_run = f"<w:r>{shape_xml}</w:r>" if shape_xml else ""
    return f'<w:p>{num_pr}<w:r><w:t xml:space="preserve">{text}</w:t></w:r>{shape_run}</w:p>'


def _drawingml_text_box_xml(content_xml: str, placement: str = "anchor") -> str:
    """XML of a `w:drawing` text box holding the paragraphs in `content_xml`.

    `placement` is "anchor" for a floating shape and "inline" for an inline one.
    """
    return (
        f"<w:drawing><wp:{placement}><a:graphic><a:graphicData"
        ' uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp>'
        f"<wps:txbx><w:txbxContent>{content_xml}</w:txbxContent></wps:txbx><wps:bodyPr/>"
        f"</wps:wsp></a:graphicData></a:graphic></wp:{placement}></w:drawing>"
    )


def _vml_text_box_xml(content_xml: str, placement: str = "anchor") -> str:
    """XML of a VML `w:pict` text box holding the paragraphs in `content_xml`.

    `placement` is "anchor" for a floating shape and "inline" for an inline one.
    """
    position = "position:absolute;" if placement == "anchor" else ""
    return (
        f'<w:pict><v:shape style="{position}width:144pt;height:72pt"><v:textbox>'
        f"<w:txbxContent>{content_xml}</w:txbxContent></v:textbox></v:shape></w:pict>"
    )


def _text_box_xml(content_xml: str, placement: str = "anchor") -> str:
    """XML of a text box the way Word writes it: a DrawingML shape and a VML copy of it.

    A reader that cannot read the DrawingML shape in `mc:Choice` reads the copy in `mc:Fallback`.
    """
    return (
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"{_drawingml_text_box_xml(content_xml, placement)}</mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(content_xml, placement)}</mc:Fallback>"
        "</mc:AlternateContent>"
    )


def _add_shape_run(paragraph: Paragraph, shape_xml: str) -> None:
    """Append a run holding `shape_xml` to `paragraph`, which anchors the shape."""
    paragraph._p.append(parse_xml(f"<w:r {_SHAPE_NS}>{shape_xml}</w:r>"))


def _table_xml(content_xml: str) -> str:
    """XML of a `w:tbl` with one cell, which holds the paragraphs in `content_xml`."""
    return f"<w:tbl><w:tr><w:tc>{content_xml}</w:tc></w:tr></w:tbl>"


@pytest.mark.parametrize("placement", ["anchor", "inline"])
def test_partition_docx_emits_box_tables_at_the_anchor_page_in_block_order(tmp_path, placement):
    document = docx.Document()
    anchor = document.add_paragraph("Body ")
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("Name", "Role"), ("Alice", "Engineer")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    table_xml = table._tbl.xml
    document.element.body.remove(table._tbl)
    box = _text_box_xml(
        _box_paragraph_xml("Before table.") + table_xml + _box_paragraph_xml("After table."),
        placement,
    )
    _add_shape_run(anchor, box)
    anchor.add_run("text.")
    _add_shape_run(anchor, "<w:lastRenderedPageBreak/><w:t>Next page.</w:t>")
    _add_shape_run(anchor, _text_box_xml(_table_xml(_box_paragraph_xml("Second table."))))
    path = str(tmp_path / "box-tables.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [(e.text, e.metadata.page_number) for e in elements] == [
        ("Body text.", 1),
        ("Before table.", 1),
        ("Name Role Alice Engineer", 1),
        ("After table.", 1),
        ("", None),
        ("Next page.", 2),
        ("Second table.", 2),
    ]
    assert [e.metadata.text_as_html for e in elements if isinstance(e, Table)] == [
        "<table><tr><td>Name</td><td>Role</td></tr><tr><td>Alice</td><td>Engineer</td></tr></table>",
        "<table><tr><td>Second table.</td></tr></table>",
    ]


@pytest.mark.parametrize("with_fallback", [False, True])
def test_partition_docx_keeps_sibling_captions_in_an_inline_table_group(tmp_path, with_fallback):
    document = docx.Document()
    group_namespace = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
    boxes = "".join(
        f"<wps:wsp><wps:txbx><w:txbxContent>{content}</w:txbxContent></wps:txbx></wps:wsp>"
        for content in (
            _box_paragraph_xml("First caption."),
            _table_xml(_box_paragraph_xml("Table cell.")),
            _box_paragraph_xml("Last caption."),
        )
    )
    shape = (
        f'<w:drawing><wp:inline><a:graphic><a:graphicData uri="{group_namespace}">'
        f'<wpg:wgp xmlns:wpg="{group_namespace}">{boxes}</wpg:wgp>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing>"
    )
    if with_fallback:
        copy = _vml_text_box_xml(_table_xml(_box_paragraph_xml("Fallback cell.")))
        shape = (
            f'<mc:AlternateContent xmlns:wpg="{group_namespace}"><mc:Choice Requires="wpg">'
            f"{shape}</mc:Choice><mc:Fallback>{copy}</mc:Fallback></mc:AlternateContent>"
        )
    _add_shape_run(document.add_paragraph("Anchor."), shape)
    path = str(tmp_path / "inline-group.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == [
        "Anchor.",
        "First caption.",
        "Table cell.",
        "Last caption.",
    ]
    assert isinstance(elements[2], Table)
    assert elements[2].metadata.text_as_html == "<table><tr><td>Table cell.</td></tr></table>"


def test_partition_docx_recovers_a_table_anchored_inside_an_inline_box(tmp_path):
    document = docx.Document()
    anchor = document.add_paragraph("Start")
    _add_shape_run(anchor, _drawingml_text_box_xml(_box_paragraph_xml(" inline"), "inline"))
    inner = _text_box_xml(_table_xml(_box_paragraph_xml("Nested table.")))
    _add_shape_run(
        anchor, _text_box_xml(_box_paragraph_xml("Nested anchor.", shape_xml=inner), "inline")
    )
    anchor.add_run(" end.")
    path = str(tmp_path / "nested-inline-table.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Start inline end.", "Nested anchor.", "Nested table."]
    assert isinstance(elements[2], Table)
    assert elements[2].metadata.text_as_html == "<table><tr><td>Nested table.</td></tr></table>"


@pytest.mark.parametrize("placement", ["inline", "anchor"])
@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_docx_preserves_all_shapes_in_box_table_cells(
    tmp_path, placement, infer_table_structure
):
    document = docx.Document()
    first_shape = _drawingml_text_box_xml(_box_paragraph_xml(" First shape."), "inline")
    second_shape = _drawingml_text_box_xml(_box_paragraph_xml(" Second shape."), "inline")
    floating_shape = _text_box_xml(_box_paragraph_xml(" Floating shape."), "anchor")
    vml_shape = _vml_text_box_xml(_box_paragraph_xml(" VML shape."))
    deleted_shape = (
        f"<w:del>{_drawingml_text_box_xml(_box_paragraph_xml(' Deleted shape.'), 'inline')}</w:del>"
    )
    table_xml = (
        "<w:tbl><w:tr>"
        f"<w:tc>{_box_paragraph_xml('Cell one.', shape_xml=first_shape)}</w:tc>"
        f"<w:tc>{_box_paragraph_xml('Cell two.', shape_xml=second_shape + floating_shape)}</w:tc>"
        f"<w:tc>{_box_paragraph_xml('Cell three.', shape_xml=vml_shape + deleted_shape)}</w:tc>"
        "</w:tr></w:tbl>"
    )
    caption_shape = _drawingml_text_box_xml(_box_paragraph_xml(" Cap."), "inline")
    box_content = (
        _box_paragraph_xml("Before caption.", shape_xml=caption_shape)
        + table_xml
        + _box_paragraph_xml("After caption.")
    )
    _add_shape_run(document.add_paragraph("Anchor."), _text_box_xml(box_content, placement))
    path = str(tmp_path / "box-table-cell-shapes.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert [e.text for e in elements] == [
        "Anchor.",
        "Before caption. Cap.",
        "Cell one. First shape. Cell two. Second shape. Floating shape. Cell three. VML shape.",
        "After caption.",
    ]
    tables = [e for e in elements if isinstance(e, Table)]
    assert len(tables) == 1
    expected_html = (
        "<table><tr>"
        "<td>Cell one. First shape.</td>"
        "<td>Cell two. Second shape. Floating shape.</td>"
        "<td>Cell three. VML shape.</td>"
        "</tr></table>"
        if infer_table_structure
        else None
    )
    assert tables[0].metadata.text_as_html == expected_html


def test_partition_docx_excludes_deleted_and_moved_away_box_tables(tmp_path):
    document = docx.Document()
    anchor = document.add_paragraph("Anchor.")
    hidden = _table_xml(_box_paragraph_xml("Hidden."))
    visible = _table_xml(_box_paragraph_xml("Visible."))
    for revision in ("del", "moveFrom"):
        shape = _drawingml_text_box_xml(hidden)
        anchor._p.append(parse_xml(f"<w:{revision} {_SHAPE_NS}><w:r>{shape}</w:r></w:{revision}>"))
        _add_shape_run(anchor, f"<w:{revision}>{shape}</w:{revision}>")
        inline = _drawingml_text_box_xml(hidden, "inline")
        _add_shape_run(anchor, f"<w:{revision}>{inline}</w:{revision}>")
    _add_shape_run(
        anchor,
        _text_box_xml(
            f"<w:del>{hidden}</w:del><w:ins>{_content_control_xml(visible)}</w:ins>"
            f"<w:moveFrom>{hidden}</w:moveFrom>"
        ),
    )
    path = str(tmp_path / "tracked-tables.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Anchor.", "Visible."]
    assert isinstance(elements[1], Table)
    assert elements[1].metadata.text_as_html == "<table><tr><td>Visible.</td></tr></table>"


@pytest.mark.parametrize(
    ("requires", "choice_has_box", "fallback_kind", "selected"),
    [
        (' Requires="wps"', True, "box", "Choice"),
        (' Requires="wpg"', True, "box", "Choice"),
        (' Requires="wpg wps"', True, "box", "Choice"),
        (' Requires="wps v"', True, "box", "Fallback"),
        (' xmlns:wpg="urn:unsupported" Requires="wpg"', True, "box", "Fallback"),
        (' Requires="wpc"', True, "box", "Choice"),
        (' Requires="v"', True, "box", "Fallback"),
        ("", True, "box", "Fallback"),
        (' Requires=" "', True, "box", "Fallback"),
        (' Requires="unknown"', True, "missing", "Choice"),
        (' Requires="unknown"', True, "picture", "Choice"),
        ("", True, "missing", "Choice"),
        (' Requires="unknown"', False, "box", "Fallback"),
    ],
)
def test_partition_docx_reads_box_paragraphs_and_tables_from_one_branch(
    tmp_path, requires, choice_has_box, fallback_kind, selected
):
    document = docx.Document()

    def box_content(label):
        cell = _box_paragraph_xml(f"{label} cell", shape_xml=_INLINE_TEXT_BOX_XML)
        return _box_paragraph_xml(label) + _table_xml(cell)

    anchor = document.add_paragraph("Anchor.")
    choice = _drawingml_text_box_xml(box_content("Choice")) if choice_has_box else "<w:drawing/>"
    fallback = {
        "box": f"<mc:Fallback>{_vml_text_box_xml(box_content('Fallback'))}</mc:Fallback>",
        "picture": "<mc:Fallback><w:pict/></mc:Fallback>",
        "missing": "",
    }[fallback_kind]
    _add_shape_run(
        anchor,
        # wpg and wpc are declared only on Word's document root.
        "<mc:AlternateContent>"
        f"<mc:Choice{requires}>{choice}</mc:Choice>{fallback}</mc:AlternateContent>",
    )
    path = str(tmp_path / "alternate-box-table.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Anchor.", selected, f"{selected} cell Inner."]
    assert isinstance(elements[2], Table)
    assert (
        elements[2].metadata.text_as_html
        == f"<table><tr><td>{selected} cell Inner.</td></tr></table>"
    )
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=True,
        )._document_text
        == f"Anchor. {selected} {selected} cellInner."
    )


@pytest.mark.parametrize(
    ("choice_xml", "expected_text"),
    [
        ('<w:t xml:space="preserve"> Choice content.</w:t>', "Anchor. Choice content."),
        ("<w:drawing/>", "Anchor."),
    ],
)
def test_partition_docx_respects_supported_choice_without_box(tmp_path, choice_xml, expected_text):
    document = docx.Document()
    anchor = document.add_paragraph("Anchor.")
    fallback_box = _vml_text_box_xml(
        _box_paragraph_xml("Fallback para.") + _table_xml(_box_paragraph_xml("Fallback cell."))
    )
    _add_shape_run(
        anchor,
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"{choice_xml}</mc:Choice>"
        f"<mc:Fallback>{fallback_box}</mc:Fallback></mc:AlternateContent>",
    )
    path = str(tmp_path / "supported-choice-no-box.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == [expected_text]
    assert not any(isinstance(e, Table) for e in elements)
    assert (
        DocxPartitionerOptions(
            file_path=path,
            file=None,
            include_page_breaks=True,
            infer_table_structure=True,
        )._document_text
        == expected_text
    )


def test_partition_docx_skips_a_box_inside_an_unread_nested_fallback(tmp_path):
    document = docx.Document()
    hidden = _vml_text_box_xml(_box_paragraph_xml("Hidden."))
    table = _table_xml(_box_paragraph_xml("Visible."))
    _add_shape_run(
        document.add_paragraph(),
        '<mc:AlternateContent><mc:Choice Requires="unknown"><mc:AlternateContent>'
        f'<mc:Choice Requires="wps"><w:drawing/></mc:Choice><mc:Fallback>{hidden}</mc:Fallback>'
        f"</mc:AlternateContent></mc:Choice><mc:Fallback>{_vml_text_box_xml(table)}</mc:Fallback>"
        "</mc:AlternateContent>",
    )
    path = str(tmp_path / "nested-fallback.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=False)

    assert [(type(e), e.text, e.metadata.text_as_html) for e in elements] == [
        (Table, "Visible.", None)
    ]


@pytest.mark.parametrize("placement", ["inline", "anchor"])
def test_partition_docx_enforces_table_max_cells_for_box_tables(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, placement: str
):
    document = docx.Document()
    body_table = document.add_table(rows=1, cols=2)
    body_table.cell(0, 0).text = "B1"
    body_table.cell(0, 1).text = "B2"
    box_table_xml = (
        "<w:tbl><w:tr>"
        f"<w:tc>{_box_paragraph_xml('T1')}</w:tc>"
        f"<w:tc>{_box_paragraph_xml('T2')}</w:tc>"
        "</w:tr></w:tbl>"
    )
    _add_shape_run(document.add_paragraph("Anchor."), _text_box_xml(box_table_xml, placement))
    path = str(tmp_path / "box-table-max-cells.docx")
    document.save(path)
    # -- body table consumes 2 of 3 allowed cells; the 2-cell box table exceeds the remaining cap --
    monkeypatch.setenv("DOCX_TABLE_MAX_CELLS", "3")

    elements = partition_docx(path)

    tables = [e for e in elements if isinstance(e, Table)]
    assert len(tables) == 2
    assert tables[0].text == "B1 B2"
    assert tables[0].metadata.text_as_html == "<table><tr><td>B1</td><td>B2</td></tr></table>"
    assert tables[1].text == "T1 T2"
    assert tables[1].metadata.text_as_html is None


@pytest.mark.parametrize("placement", ["inline", "anchor"])
@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_docx_emits_empty_and_shape_only_box_tables(
    tmp_path: pathlib.Path, placement: str, infer_table_structure: bool
):
    document = docx.Document()
    cell_shape = _drawingml_text_box_xml(_box_paragraph_xml(" ShapeOnly."), "inline")
    mixed_shape = _vml_text_box_xml(_box_paragraph_xml(" MixedShape."))
    empty_table = "<w:tbl><w:tr><w:tc><w:p/></w:tc><w:tc><w:p/></w:tc></w:tr></w:tbl>"
    shape_only_table = (
        "<w:tbl><w:tr>"
        "<w:tc><w:p/></w:tc>"
        f"<w:tc><w:p><w:r>{cell_shape}</w:r></w:p></w:tc>"
        "</w:tr></w:tbl>"
    )
    mixed_table = (
        "<w:tbl><w:tr>"
        "<w:tc><w:p/></w:tc>"
        f"<w:tc><w:p><w:r>{mixed_shape}</w:r></w:p></w:tc>"
        f"<w:tc>{_box_paragraph_xml('Value')}</w:tc>"
        "</w:tr></w:tbl>"
    )
    _add_shape_run(
        document.add_paragraph("Anchor."),
        _text_box_xml(empty_table + shape_only_table + mixed_table, placement),
    )
    path = str(tmp_path / "empty-shape-box-tables.docx")
    document.save(path)

    elements = partition_docx(path, infer_table_structure=infer_table_structure)

    assert [e.text for e in elements] == [
        "Anchor.",
        "",
        "ShapeOnly.",
        "MixedShape. Value",
    ]
    tables = [e for e in elements if isinstance(e, Table)]
    assert len(tables) == 3
    assert tables[0].metadata.text_as_html == (
        "<table><tr><td/><td/></tr></table>" if infer_table_structure else None
    )
    assert tables[1].metadata.text_as_html == (
        "<table><tr><td/><td>ShapeOnly.</td></tr></table>" if infer_table_structure else None
    )
    assert tables[2].metadata.text_as_html == (
        "<table><tr><td/><td>MixedShape.</td><td>Value</td></tr></table>"
        if infer_table_structure
        else None
    )


def _content_control_xml(content_xml: str) -> str:
    """XML of a block-level content control (`w:sdt`) holding the paragraphs in `content_xml`."""
    return f"<w:sdt><w:sdtContent>{content_xml}</w:sdtContent></w:sdt>"


@pytest.mark.parametrize(
    "text_box_xml",
    [
        pytest.param(_text_box_xml, id="DrawingML-with-VML-fallback"),
        pytest.param(_drawingml_text_box_xml, id="DrawingML-only"),
        pytest.param(_vml_text_box_xml, id="VML-only"),
    ],
)
def test_partition_docx_partitions_the_paragraphs_of_a_floating_text_box_after_its_anchor(
    text_box_xml: Callable[[str], str], tmp_path: pathlib.Path
):
    document = docx.Document()
    document.add_paragraph("Summary of the quarter.")
    _add_shape_run(
        document.add_paragraph("Paragraph with a text box."),
        text_box_xml(
            _box_paragraph_xml("Revenue grew by ten percent.")
            + _box_paragraph_xml("Costs stayed flat.")
        ),
    )
    document.add_paragraph("Details follow.")
    path = str(tmp_path / "text-box.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- each paragraph once, so not again from the VML copy of the box --
    assert [e.text for e in elements] == [
        "Summary of the quarter.",
        "Paragraph with a text box.",
        "Revenue grew by ten percent.",
        "Costs stayed flat.",
        "Details follow.",
    ]


def test_partition_docx_partitions_a_VML_text_box_in_line_with_text_like_a_floating_one(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    _add_shape_run(
        document.add_paragraph("Paragraph with a text box."),
        _vml_text_box_xml(_box_paragraph_xml("In the box."), placement="inline"),
    )
    document.add_paragraph("After.")
    path = str(tmp_path / "vml-text-box.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- only the runs of an inline DrawingML shape (`wp:inline`) are part of the text of its
    # -- paragraph. A VML text box outside `mc:Fallback`, as Word 2007 writes one, gives elements
    # -- of its own whether or not it floats --
    assert [e.text for e in elements] == ["Paragraph with a text box.", "In the box.", "After."]


def test_partition_docx_reads_a_document_whose_only_text_is_in_a_floating_text_box(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    _add_shape_run(
        document.add_paragraph(),
        _text_box_xml(
            _box_paragraph_xml("Here is a short text:")
            + _box_paragraph_xml("The sun was setting, casting a warm glow over the city.")
            + "<w:p/>"
        ),
    )
    path = str(tmp_path / "text-box-only.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (NarrativeText, "Here is a short text:"),
        (NarrativeText, "The sun was setting, casting a warm glow over the city."),
    ]


@pytest.mark.parametrize(
    ("placement", "expected_text"),
    [
        pytest.param("anchor", "Annual report\nConfidential\nPage 1", id="floating"),
        # -- the text of an inline shape is part of the paragraph it is in --
        pytest.param("inline", "Annual report Confidential Page 1", id="inline"),
    ],
)
def test_partition_docx_keeps_the_text_of_a_text_box_in_a_header_and_a_footer(
    placement: str, expected_text: str, tmp_path: pathlib.Path
):
    document = docx.Document()
    document.add_paragraph("Revenue grew by ten percent.")
    section = document.sections[0]
    for part in (section.header, section.footer):
        part.paragraphs[0].text = "Annual report"
        _add_shape_run(
            part.paragraphs[0],
            _text_box_xml(
                _box_paragraph_xml("Confidential") + _box_paragraph_xml("Page 1"), placement
            ),
        )
    path = str(tmp_path / "text-box-in-header.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- the text of each box once, so not again from the VML copy of the box --
    assert [(type(e), e.text) for e in elements] == [
        (Header, expected_text),
        (NarrativeText, "Revenue grew by ten percent."),
        (Footer, expected_text),
    ]


@pytest.mark.parametrize(
    ("placement", "expected_text"),
    [
        pytest.param("anchor", "Signed by Ada Smith", id="floating"),
        pytest.param("inline", "Signed by Ada Smith", id="inline"),
    ],
)
def test_partition_docx_keeps_the_text_of_a_text_box_in_a_table_cell(
    placement: str, expected_text: str, tmp_path: pathlib.Path
):
    document = docx.Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Signed by"
    table.cell(0, 1).text = "3 May"
    name = "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Ada Smith</w:t></w:r></w:p>"
    _add_shape_run(table.cell(0, 0).paragraphs[0], _text_box_xml(name, placement))
    path = str(tmp_path / "text-box-in-cell.docx")
    document.save(path)

    [element] = partition_docx(path)

    assert element.text == f"{expected_text} 3 May"
    assert element.metadata.text_as_html == (
        f"<table><tr><td>{expected_text}</td><td>3 May</td></tr></table>"
    )
    assert element.metadata.emphasized_text_contents == ["Ada Smith"]
    assert element.metadata.emphasized_text_tags == ["b"]


def test_partition_docx_detects_the_language_from_the_text_of_an_element_with_an_inline_shape():
    """`( draft )` instead of `(draft)` would be enough to take this short text for Danish."""
    document = docx.Document()
    paragraph = document.add_paragraph("Annual budget (")
    _add_shape_run(paragraph, _text_box_xml(_box_paragraph_xml("draft"), "inline"))
    paragraph.add_run(")")
    file = io.BytesIO()
    document.save(file)

    [element] = partition_docx(file=file)

    assert element.text == "Annual budget (draft)"
    assert element.metadata.languages == ["eng"]
    assert type(element) is Text


def test_partition_docx_makes_a_list_item_of_each_bulleted_paragraph_in_a_text_box(
    tmp_path: pathlib.Path,
):
    path = _numbered_docx(tmp_path, [("Lorem Ipsum", None, 0)])
    document = docx.Document(path)
    _add_shape_run(
        document.add_paragraph(),
        _text_box_xml(
            "".join(_box_paragraph_xml(text, num_id=2) for text in ("Aaa", "Bbb", "ccc"))
        ),
    )
    document.save(path)

    elements = partition_docx(path)

    assert [(type(e), e.text) for e in elements] == [
        (Text, "Lorem Ipsum"),
        (ListItem, "Aaa"),
        (ListItem, "Bbb"),
        (ListItem, "ccc"),
    ]


def test_partition_docx_numbers_a_text_box_apart_from_the_body(tmp_path: pathlib.Path):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0)])
    document = docx.Document(path)
    anchor = document.add_paragraph("This paragraph introduces the items.")
    # -- "gamma" starts page two, so a text box on page one doesn't move it on its page --
    gamma = document.add_paragraph()
    gamma._p.append(parse_xml(f"<w:r {_W_NS}><w:lastRenderedPageBreak/><w:t>gamma</w:t></w:r>"))
    _add_direct_num_pr(gamma)
    document.save(path)
    elements_without_text_box = partition_docx(path)
    _add_shape_run(anchor, _text_box_xml(_box_paragraph_xml("beta", num_id=1)))
    document.save(path)

    elements = partition_docx(path)

    # -- Word numbers the paragraphs of a text box apart from those of the body --
    assert [(type(e), e.text) for e in elements] == [
        (ListItem, "1. alpha"),
        (NarrativeText, "This paragraph introduces the items."),
        (ListItem, "1. beta"),
        (PageBreak, ""),
        (ListItem, "2. gamma"),
    ]
    # -- so each body element keeps the label and the id it has without the text box --
    assert [(e.text, e.id) for e in elements if e.text != "1. beta"] == [
        (e.text, e.id) for e in elements_without_text_box
    ]


def test_partition_docx_includes_a_box_heading_in_the_hierarchy_and_title_chunks(tmp_path):
    document = docx.Document()
    document.add_heading("Introduction", level=1)
    anchor = document.add_paragraph("This paragraph introduces the results.")
    document.add_paragraph("Revenue increased this quarter.")
    path = str(tmp_path / "headings.docx")
    document.save(path)
    before = partition_docx(path)

    _add_shape_run(
        anchor,
        _text_box_xml(
            '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Results</w:t></w:r></w:p>'
        ),
    )
    document.save(path)
    elements = partition_docx(path)

    assert [e.id for e in elements[:2]] == [e.id for e in before[:2]]
    assert elements[-1].id != before[-1].id
    assert before[-1].metadata.parent_id == before[0].id
    assert isinstance(elements[2], Title)
    assert elements[2].metadata.parent_id == elements[0].id
    assert elements[-1].metadata.parent_id == elements[2].id
    assert [c.text for c in chunk_by_title(elements, combine_text_under_n_chars=0)] == [
        "Introduction\n\nThis paragraph introduces the results.",
        "Results\n\nRevenue increased this quarter.",
    ]


def test_partition_docx_preserves_existing_list_types_outside_floating_boxes(tmp_path):
    path = _numbered_docx(tmp_path, [])
    document = docx.Document(path)
    inline = document.add_paragraph("First ")
    _add_shape_run(inline, _text_box_xml(_box_paragraph_xml("item", num_id=1), placement="inline"))
    tracked = document.add_paragraph("Second item")
    tracked._p.get_or_add_pPr().append(
        parse_xml(
            f'<w:pPrChange {_W_NS} w:id="1" w:author="Editor"><w:pPr><w:numPr>'
            '<w:numId w:val="1"/></w:numPr></w:pPr></w:pPrChange>'
        )
    )
    document.save(path)
    expected = [(ListItem, "First item"), (ListItem, "Second item")]
    assert [(type(e), e.text) for e in partition_docx(path)] == expected

    # A separate box must not hide numbering that still belongs to the inline holder.
    _add_shape_run(inline, _text_box_xml(_box_paragraph_xml("Box.", num_id=1)))
    document.save(path)
    assert [(type(e), e.text) for e in partition_docx(path)] == [
        expected[0],
        (ListItem, "1. Box."),
        expected[1],
    ]


def test_partition_docx_numbers_the_paragraphs_of_each_text_box_on_their_own(
    tmp_path: pathlib.Path,
):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0)])
    document = docx.Document(path)
    _add_shape_run(
        document.add_paragraph(),
        _text_box_xml(_box_paragraph_xml("beta", num_id=1) + _box_paragraph_xml("gamma", num_id=1)),
    )
    _add_direct_num_pr(document.add_paragraph("delta"))
    _add_shape_run(document.add_paragraph(), _text_box_xml(_box_paragraph_xml("epsilon", num_id=1)))
    document.save(path)

    elements = partition_docx(path)

    # -- a list goes on through the paragraphs of a text box and starts again in the next one --
    assert [e.text for e in elements] == [
        "1. alpha",
        "1. beta",
        "2. gamma",
        "2. delta",
        "1. epsilon",
    ]


def test_partition_docx_keeps_a_list_restart_in_a_text_box_out_of_the_body(tmp_path: pathlib.Path):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0)])
    document = docx.Document(path)
    # -- numId 3 continues the list of numId 1, but restarts it at 5 where it is first used --
    _add_shape_run(document.add_paragraph(), _text_box_xml(_box_paragraph_xml("beta", num_id=3)))
    _add_direct_num_pr(document.add_paragraph("gamma"), num_id=3)
    document.save(path)

    elements = partition_docx(path)

    # -- the restart in the text box doesn't count as the first use of numId 3 in the body --
    assert [e.text for e in elements] == ["1. alpha", "5. beta", "5. gamma"]


@pytest.mark.parametrize(
    ("table_xml", "expected_texts"),
    [
        pytest.param(
            _table_xml(_box_paragraph_xml("in the table", num_id=1)),
            ["1. alpha", "1. beta", "2. in the table", "3. gamma", "2. delta"],
            id="in-a-table",
        ),
        # -- the numbered paragraph of a table nested in that table counts in the list of the text
        # -- box too, not in the list of the body --
        pytest.param(
            _table_xml(
                _table_xml(_box_paragraph_xml("in the inner table", num_id=1))
                + _box_paragraph_xml("in the outer table", num_id=1)
            ),
            [
                "1. alpha",
                "1. beta",
                "2. in the inner table 3. in the outer table",
                "4. gamma",
                "2. delta",
            ],
            id="in-a-table-in-a-table",
        ),
    ],
)
def test_partition_docx_counts_the_numbered_paragraphs_of_a_table_in_a_text_box(
    table_xml: str, expected_texts: list[str], tmp_path: pathlib.Path
):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0)])
    document = docx.Document(path)
    _add_shape_run(
        document.add_paragraph(),
        _text_box_xml(
            _box_paragraph_xml("beta", num_id=1) + table_xml + _box_paragraph_xml("gamma", num_id=1)
        ),
    )
    _add_direct_num_pr(document.add_paragraph("delta"))
    document.save(path)

    elements = partition_docx(path)

    assert isinstance(elements[2], Table)
    assert [e.text for e in elements] == expected_texts


def test_partition_docx_keeps_a_list_restart_in_a_table_in_a_text_box_in_that_text_box(
    tmp_path: pathlib.Path,
):
    path = _numbered_docx(tmp_path, [("alpha", 1, 0)])
    document = docx.Document(path)
    # -- numId 3 continues the list of numId 1, but restarts it at 5 where it is first used --
    _add_shape_run(
        document.add_paragraph(),
        _text_box_xml(
            _table_xml(_box_paragraph_xml("in the table", num_id=3))
            + _box_paragraph_xml("beta", num_id=3)
        ),
    )
    _add_direct_num_pr(document.add_paragraph("gamma"), num_id=3)
    document.save(path)

    elements = partition_docx(path)

    # -- the table holds the first use of numId 3 in the text box, so "beta" goes on from it, and
    # -- the body still restarts the list where the body first uses numId 3 --
    assert [e.text for e in elements] == ["1. alpha", "5. in the table", "6. beta", "5. gamma"]


@pytest.mark.parametrize(
    ("placement", "expected_box_texts"),
    [
        pytest.param("anchor", ["Outer one.", "Outer two.", "Inner."], id="floating-in-floating"),
        # -- the text of an inline shape is part of the paragraph it is in --
        pytest.param("inline", ["Outer one.", "Outer two.Inner."], id="inline-in-floating"),
    ],
)
def test_partition_docx_partitions_each_paragraph_of_nested_text_boxes_once(
    placement: str, expected_box_texts: list[str], tmp_path: pathlib.Path
):
    document = docx.Document()
    inner_box_xml = _text_box_xml(_box_paragraph_xml("Inner."), placement)
    _add_shape_run(
        document.add_paragraph("Anchor."),
        _text_box_xml(
            _box_paragraph_xml("Outer one.")
            + _box_paragraph_xml("Outer two.", shape_xml=inner_box_xml)
        ),
    )
    document.add_paragraph("After.")
    path = str(tmp_path / "nested-text-boxes.docx")
    document.save(path)

    elements = partition_docx(path)

    assert [e.text for e in elements] == ["Anchor.", *expected_box_texts, "After."]


_INLINE_TEXT_BOX_XML = _drawingml_text_box_xml(_box_paragraph_xml("Inner."), placement="inline")


@pytest.mark.parametrize(
    ("style", "shape_text", "expected_text", "start_index"),
    [
        ("List Bullet", "\u2022 ", "guide", 0),
        ("List Bullet", "\u2022 Read the ", "Read the guide", 9),
        ("Normal", "Read the ", "Read the guide", 9),
    ],
)
def test_partition_docx_counts_the_text_of_an_inline_shape_in_the_offset_of_a_link(
    tmp_path: pathlib.Path, style: str, shape_text: str, expected_text: str, start_index: int
):
    path = str(tmp_path / "link-after-inline-shape.docx")
    document = docx.Document()
    paragraph = document.add_paragraph(style=style)
    _add_shape_run(
        paragraph, _drawingml_text_box_xml(_box_paragraph_xml(shape_text), placement="inline")
    )
    url_id = document.part.relate_to(
        "https://example.com/",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    paragraph._p.append(
        parse_xml(
            f'<w:hyperlink {_W_NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'relationships" r:id="{url_id}"><w:r><w:t>guide</w:t></w:r></w:hyperlink>'
        )
    )
    document.save(path)

    (element,) = partition_docx(path)

    assert element.text == expected_text
    assert element.metadata.links == [
        {"text": "guide", "url": "https://example.com/", "start_index": start_index}
    ]
    assert element.text[start_index:] == "guide"


@pytest.mark.parametrize("nested", [False, True], ids=["body", "nested-box"])
def test_partition_docx_reads_one_representation_of_a_floating_text_box(
    tmp_path: pathlib.Path,
    nested: bool,
):
    paragraph = _box_paragraph_xml("Box.", shape_xml=_INLINE_TEXT_BOX_XML)
    # The fallback stores the same inline text in a cell. It must not leak into the anchor
    # when the chosen representation emits it as part of the box paragraph.
    fallback = _vml_text_box_xml(_table_xml(paragraph))
    document = docx.Document()
    alternate = (
        '<mc:AlternateContent><mc:Choice Requires="a"><w:drawing/></mc:Choice>'
        '<mc:Choice Requires="wps">'
        f'{_drawingml_text_box_xml(paragraph)}</mc:Choice><mc:Choice Requires="v">'
        f"{_vml_text_box_xml(_box_paragraph_xml('Other representation.'))}</mc:Choice>"
        f"<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>"
    )
    if nested:
        alternate = _text_box_xml(_box_paragraph_xml("Outer.", shape_xml=alternate))
    _add_shape_run(document.add_paragraph("Anchor."), alternate)
    path = str(tmp_path / "alternate-text-box.docx")
    document.save(path)

    expected = ["Anchor.", "Outer.", "Box.Inner."] if nested else ["Anchor.", "Box.Inner."]
    assert [e.text for e in partition_docx(path)] == expected


@pytest.mark.parametrize(
    ("box_content_xml", "expected_texts"),
    [
        pytest.param(
            _table_xml(_box_paragraph_xml("Cell.", shape_xml=_INLINE_TEXT_BOX_XML)),
            ["Anchor.", "Cell. Inner.", "In the box."],
            id="in-a-table",
        ),
        pytest.param(
            _content_control_xml(
                _content_control_xml(_box_paragraph_xml("Control.", shape_xml=_INLINE_TEXT_BOX_XML))
            ),
            ["Anchor.", "Control.Inner.", "In the box."],
            id="in-nested-content-controls",
        ),
        pytest.param(
            '<w:p><w:hyperlink w:anchor="top">'
            f"<w:r>{_INLINE_TEXT_BOX_XML}</w:r></w:hyperlink></w:p>",
            ["Anchor.Inner.", "In the box."],
            id="in-a-hyperlink",
        ),
        # -- the text box holding the shape is then anchored in a box paragraph, which gets it --
        pytest.param(
            _box_paragraph_xml(
                "Outer.",
                shape_xml=_text_box_xml(
                    _table_xml(_box_paragraph_xml("Cell.", shape_xml=_INLINE_TEXT_BOX_XML))
                ),
            ),
            ["Anchor.", "Outer.", "Cell. Inner.", "In the box."],
            id="in-a-table-in-a-nested-text-box",
        ),
    ],
)
def test_partition_docx_partitions_nested_inline_shape_text_once(
    box_content_xml: str, expected_texts: list[str], tmp_path: pathlib.Path
):
    document = docx.Document()
    _add_shape_run(
        document.add_paragraph("Anchor."),
        _text_box_xml(box_content_xml + _box_paragraph_xml("In the box.")),
    )
    document.add_paragraph("After.")
    path = str(tmp_path / "inline-shape-in-a-text-box.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- unwrapping content controls exposes their paragraph as a box paragraph. Inline shapes
    # -- in table cells or hyperlinks still contribute to the nearest enclosing anchor read here. --
    assert [e.text for e in elements] == [*expected_texts, "After."]


@pytest.mark.parametrize("nested_choice", [False, True], ids=["direct", "nested-choice"])
def test_partition_docx_keeps_the_text_of_an_inline_shape_in_a_fallback_only_text_box(
    tmp_path: pathlib.Path,
    nested_choice: bool,
):
    document = docx.Document()
    # -- the DrawingML shape in `mc:Choice` holds no text box, so the only text box is the VML one
    # -- in `mc:Fallback`, which is not read --
    fallback_text_box_xml = _vml_text_box_xml(
        _box_paragraph_xml("Para.", shape_xml=_INLINE_TEXT_BOX_XML)
    )
    if nested_choice:
        fallback_text_box_xml = (
            '<mc:AlternateContent><mc:Choice Requires="v">'
            f"{fallback_text_box_xml}</mc:Choice></mc:AlternateContent>"
        )
    _add_shape_run(
        document.add_paragraph("Anchor."),
        '<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic>'
        '<a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        "<wps:wsp><wps:bodyPr/></wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing>"
        f"</mc:Choice><mc:Fallback>{fallback_text_box_xml}</mc:Fallback></mc:AlternateContent>",
    )
    document.add_paragraph("After.")
    path = str(tmp_path / "fallback-only-text-box.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- its paragraphs give no elements, so the text of the inline shape in it stays in the text
    # -- of the paragraph the text box is anchored in --
    assert [e.text for e in elements] == ["Anchor.Inner.", "After."]


@pytest.mark.parametrize(
    ("choices", "fallback", "expected_anchor"),
    [
        pytest.param(
            '<mc:Choice Requires="wps"><mc:AlternateContent>'
            '<mc:Choice Requires="wps"><w:drawing/></mc:Choice>'
            f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('Hidden.'))}</mc:Fallback>"
            "</mc:AlternateContent></mc:Choice>",
            _vml_text_box_xml(_box_paragraph_xml("Ignored.", shape_xml=_INLINE_TEXT_BOX_XML)),
            "Anchor.Inner.",
            id="only-box-in-first-choice-is-inside-a-fallback",
        ),
        pytest.param(
            '<mc:Choice Requires="a"><w:drawing><wp:inline/></w:drawing></mc:Choice>'
            f'<mc:Choice Requires="wps">{_INLINE_TEXT_BOX_XML}</mc:Choice>',
            "<w:pict/>",
            "Anchor.",
            id="inline-only-run-keeps-first-inline",
        ),
    ],
)
def test_partition_docx_preserves_inline_text_of_a_run_without_a_separate_box(
    tmp_path, choices, fallback, expected_anchor
):
    document = docx.Document()
    anchor = document.add_paragraph("Anchor.")
    _add_shape_run(
        anchor,
        f"<mc:AlternateContent>{choices}<mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>",
    )
    _add_shape_run(anchor, _text_box_xml(_box_paragraph_xml("Separate box.")))
    path = str(tmp_path / "alternate-inline.docx")
    document.save(path)

    assert [e.text for e in partition_docx(path)] == [expected_anchor, "Separate box."]


def test_partition_docx_does_not_start_a_page_at_a_rendered_page_break_in_a_text_box(
    tmp_path: pathlib.Path,
):
    document = docx.Document()
    document.add_paragraph("Page one.")
    _add_shape_run(
        document.add_paragraph("Anchor."),
        _text_box_xml(
            '<w:p><w:r><w:t xml:space="preserve">Box start. </w:t><w:lastRenderedPageBreak/>'
            "<w:t>Box end.</w:t></w:r></w:p>"
        ),
    )
    document.add_paragraph()._p.append(
        parse_xml(f"<w:r {_W_NS}><w:lastRenderedPageBreak/><w:t>Page two.</w:t></w:r>")
    )
    path = str(tmp_path / "text-box-page-break.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- a text box floats on the page of the paragraph it is anchored in, so a page-break in it
    # -- neither splits its paragraph nor starts a page --
    assert [(e.text, e.metadata.page_number) for e in elements] == [
        ("Page one.", 1),
        ("Anchor.", 1),
        ("Box start. Box end.", 1),
        ("", None),
        ("Page two.", 2),
    ]
    assert isinstance(elements[3], PageBreak)


@pytest.mark.parametrize(
    ("runs_xml", "expected"),
    [
        pytest.param(
            "<w:r><w:t>Page one.</w:t></w:r><w:r>{text_box}</w:r>"
            "<w:r><w:lastRenderedPageBreak/><w:t>Page two.</w:t></w:r>",
            [("Page one.", 1), ("In the box.", 1), ("", None), ("Page two.", 2)],
            id="anchored-before-the-page-break",
        ),
        pytest.param(
            "<w:r><w:t>Page one.</w:t></w:r>"
            "<w:r><w:lastRenderedPageBreak/><w:t>Page two.</w:t></w:r><w:r>{text_box}</w:r>",
            [("Page one.", 1), ("", None), ("Page two.", 2), ("In the box.", 2)],
            id="anchored-after-the-page-break",
        ),
        # -- python-docx counts nothing before this page-break as content, since it doesn't check
        # -- for `mc:AlternateContent`, the way Word writes a text box, so it gives no part of the
        # -- paragraph before the break --
        pytest.param(
            "<w:r>{text_box}<w:lastRenderedPageBreak/><w:t>Page two.</w:t></w:r>",
            [("In the box.", 1), ("", None), ("Page two.", 2)],
            id="anchored-before-the-page-break-in-its-run",
        ),
        # -- python-docx splits a paragraph only at the first page-break in a hyperlink, and the
        # -- part before that break holds the whole hyperlink, so the text box after the hyperlink
        # -- is in the next part --
        pytest.param(
            '<w:r><w:t>Page one.</w:t></w:r><w:hyperlink w:anchor="top">'
            "<w:r><w:lastRenderedPageBreak/><w:t>Link</w:t></w:r>"
            "<w:r><w:lastRenderedPageBreak/><w:t>text.</w:t></w:r></w:hyperlink>"
            "<w:r>{text_box}</w:r><w:r><w:lastRenderedPageBreak/><w:t>Last page.</w:t></w:r>",
            [
                ("Page one.Linktext.", 1),
                ("", None),
                ("In the box.", 2),
                ("", None),
                ("Last page.", 3),
            ],
            id="anchored-after-a-hyperlink-with-two-page-breaks",
        ),
        # -- the same goes for two page-breaks in one run of a hyperlink --
        pytest.param(
            '<w:r><w:t>Page one.</w:t></w:r><w:hyperlink w:anchor="top">'
            "<w:r><w:lastRenderedPageBreak/><w:t>Link</w:t><w:lastRenderedPageBreak/>"
            "<w:t>text.</w:t></w:r></w:hyperlink>"
            "<w:r>{text_box}</w:r><w:r><w:lastRenderedPageBreak/><w:t>Last page.</w:t></w:r>",
            [
                ("Page one.Linktext.", 1),
                ("", None),
                ("In the box.", 2),
                ("", None),
                ("Last page.", 3),
            ],
            id="anchored-after-a-hyperlink-run-with-two-page-breaks",
        ),
    ],
)
def test_partition_docx_partitions_a_text_box_on_the_page_of_the_run_it_is_anchored_in(
    runs_xml: str, expected: list[tuple[str, int | None]], tmp_path: pathlib.Path
):
    document = docx.Document()
    runs_xml = runs_xml.replace("{text_box}", _text_box_xml(_box_paragraph_xml("In the box.")))
    paragraph = document.add_paragraph()
    for r in list(parse_xml(f"<w:p {_SHAPE_NS}>{runs_xml}</w:p>")):
        paragraph._p.append(r)
    path = str(tmp_path / "split-anchor.docx")
    document.save(path)

    elements = partition_docx(path)

    # -- a text box is on the page of the run it is anchored in, so its elements follow the part
    # -- of that paragraph on that page, before the page-break, and take its page number --
    assert [(e.text, e.metadata.page_number) for e in elements] == expected


# -- image sub-partitioning behaviors ------------------------------------------------------------


def test_partition_docx_generates_no_Image_elements_by_default():
    assert not any(
        isinstance(e, Image) for e in partition_docx(example_doc_path("contains-pictures.docx"))
    )


def test_partition_docx_uses_registered_picture_partitioner():
    class FakeParagraphPicturePartitioner:
        @classmethod
        def iter_elements(
            cls, paragraph: Paragraph, opts: DocxPartitionerOptions
        ) -> Iterator[Image]:
            call_hash = hashlib.sha1(f"{paragraph.text}{opts.strategy}".encode()).hexdigest()
            yield Image(f"Image with hash {call_hash}, strategy: {opts.strategy}")

    register_picture_partitioner(FakeParagraphPicturePartitioner)

    elements = partition_docx(example_doc_path("contains-pictures.docx"))

    # -- picture-partitioner registration has module-lifetime, so need to de-register this fake
    # -- so other tests in same test-run don't use it
    DocxPartitionerOptions._PicturePartitionerCls = None

    assert len(elements) == 11
    image_elements = [e for e in elements if isinstance(e, Image)]
    assert len(image_elements) == 6
    assert [e.text for e in image_elements] == [
        "Image with hash 429de54e71f1f0fb395b6f6191961a3ea1b64dc0, strategy: hi_res",
        "Image with hash 5e0cd2c62809377d8ce7422d8ca6b0cf5f4453bc, strategy: hi_res",
        "Image with hash 429de54e71f1f0fb395b6f6191961a3ea1b64dc0, strategy: hi_res",
        "Image with hash ccbd34be6096544babc391890cb0849c24cc046c, strategy: hi_res",
        "Image with hash a41b819c7b4a9750ec0f9198c59c2057d39c653c, strategy: hi_res",
        "Image with hash ba0dc2a1205af8f6d9e06c8d415df096b0a9c428, strategy: hi_res",
    ]


@pytest.mark.parametrize("shape", ["fallback", "nested-fallback", "both-boxes"])
def test_partition_docx_preserves_picture_context_when_reading_a_box_table(tmp_path, shape):
    document = docx.Document()
    anchor = document.add_paragraph("Anchor.", style="Heading 2")
    run = anchor.add_run()
    image_path = example_doc_path("img/example.jpg")
    run.add_picture(image_path)
    drawing = run._r.xpath("./w:drawing")[0].xml
    rid = run._r.xpath(".//a:blip/@r:embed")[0]
    anchor._p.remove(run._r)
    box = _vml_text_box_xml(
        _box_paragraph_xml("Caption.") + _table_xml(_box_paragraph_xml("Cell."))
    )
    choice = drawing
    if shape == "both-boxes":
        choice += _drawingml_text_box_xml(
            _box_paragraph_xml("Choice caption.") + _table_xml(_box_paragraph_xml("Choice cell."))
        )
    inner_requires = "wps" if shape == "both-boxes" else "unknown"
    alternate = (
        f'<mc:AlternateContent><mc:Choice Requires="{inner_requires}">{choice}</mc:Choice>'
        f"<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent>"
    )
    if shape == "nested-fallback":
        alternate = (
            f'<mc:AlternateContent><mc:Choice Requires="wps">{alternate}</mc:Choice>'
            f"<mc:Fallback>{_vml_text_box_xml(_table_xml(_box_paragraph_xml('Other cell.')))}"
            "</mc:Fallback></mc:AlternateContent>"
        )
    _add_shape_run(anchor, alternate)
    _add_shape_run(anchor, "<w:lastRenderedPageBreak/><w:t>Again.</w:t>" + drawing)
    _add_shape_run(document.add_paragraph("After."), alternate)
    path = str(tmp_path / "repeated-picture.docx")
    document.save(path)
    calls = []
    image_bytes = pathlib.Path(image_path).read_bytes()

    class Reader:
        @classmethod
        def iter_elements(cls, paragraph, opts):
            assert paragraph.part is opts.document.part
            calls.append(
                (
                    paragraph.text,
                    paragraph.style.name,
                    opts.page_number,
                    paragraph._p.getparent() is opts.document.element.body,
                    len(paragraph._p.xpath('.//*[local-name()="AlternateContent"]')),
                )
            )
            for embedded in paragraph._p.xpath(".//a:blip/@r:embed"):
                assert embedded == rid
                assert paragraph.part.related_parts[embedded].blob == image_bytes
                yield Image(f"Image on page {opts.page_number}")

    previous = DocxPartitionerOptions._PicturePartitionerCls
    register_picture_partitioner(Reader)
    try:
        elements = partition_docx(path)
    finally:
        DocxPartitionerOptions._PicturePartitionerCls = previous

    assert calls == [
        ("Anchor.", "Heading 2", 1, False, 2 if shape == "nested-fallback" else 1),
        ("Again.", "Heading 2", 2, False, 0),
        ("After.", "Normal", 2, True, 2 if shape == "nested-fallback" else 1),
    ]
    caption, cell = (
        ("Choice caption.", "Choice cell.") if shape == "both-boxes" else ("Caption.", "Cell.")
    )
    assert [e.text for e in elements] == [
        "Anchor.",
        "Image on page 1",
        caption,
        cell,
        "",
        "Again.",
        "Image on page 2",
        "After.",
        "Image on page 2",
        caption,
        cell,
    ]
    assert [
        (e.metadata.page_number, e.metadata.text_as_html) for e in elements if isinstance(e, Table)
    ] == [(page, f"<table><tr><td>{cell}</td></tr></table>") for page in (1, 2)]


@pytest.mark.parametrize("box_before_break", [True, False])
def test_partition_docx_keeps_table_text_on_a_page_omitted_by_the_picture_reader(
    tmp_path, box_before_break
):
    document = docx.Document()
    # python-docx 1.2.0 treats AlternateContent alone as an empty side of the break.
    # Resolving its Choice exposes both a drawing and ordinary run text on that side.
    anchor = document.add_paragraph()
    run = anchor.add_run()
    run.add_picture(example_doc_path("img/example.jpg"))
    drawing = run._r.xpath("./w:drawing")[0].xml
    anchor._p.remove(run._r)
    box = _drawingml_text_box_xml(_table_xml(_box_paragraph_xml("Cell.")))
    alt = (
        '<mc:AlternateContent><mc:Choice Requires="wps"><w:t>Label.</w:t>'
        f"{drawing}{box}</mc:Choice>"
        f"<mc:Fallback>{_vml_text_box_xml(_box_paragraph_xml('Other.'))}</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    other = "<w:t>Other page.</w:t>"
    left, right = (alt, other) if box_before_break else (other, alt)
    _add_shape_run(anchor, left + "<w:lastRenderedPageBreak/>" + right)
    path = str(tmp_path / "break-in-anchor-run.docx")
    document.save(path)
    calls = []

    class Reader:
        @classmethod
        def iter_elements(cls, paragraph, opts):
            calls.append((paragraph.text, opts.page_number))
            return iter(())

    expected = (
        [("Label.", 1), ("Cell.", 1), ("", None), ("Other page.", 2)]
        if box_before_break
        else [("Other page.", 1), ("", None), ("Label.", 2), ("Cell.", 2)]
    )
    assert [(e.text, e.metadata.page_number) for e in partition_docx(path)] == expected
    previous = DocxPartitionerOptions._PicturePartitionerCls
    register_picture_partitioner(Reader)
    try:
        elements = partition_docx(path)
    finally:
        DocxPartitionerOptions._PicturePartitionerCls = previous
    assert [(e.text, e.metadata.page_number) for e in elements] == expected
    assert calls == [("Other page.", 2 if box_before_break else 1)]


def test_partition_docx_does_not_send_text_box_paragraphs_to_the_picture_partitioner(
    tmp_path: pathlib.Path,
):
    paragraph_texts: list[str] = []

    class RecordingPicturePartitioner:
        @classmethod
        def iter_elements(
            cls, paragraph: Paragraph, opts: DocxPartitionerOptions
        ) -> Iterator[Image]:
            paragraph_texts.append(paragraph.text)
            return iter(())

    document = docx.Document()
    _add_shape_run(
        document.add_paragraph("Anchor."), _text_box_xml(_box_paragraph_xml("In the box."))
    )
    path = str(tmp_path / "text-box.docx")
    document.save(path)

    register_picture_partitioner(RecordingPicturePartitioner)
    try:
        elements = partition_docx(path)
    finally:
        DocxPartitionerOptions._PicturePartitionerCls = None

    # -- the paragraph a text box is anchored in, which holds the text box, is sent as before --
    assert [e.text for e in elements] == ["Anchor.", "In the box."]
    assert paragraph_texts == ["Anchor."]


# -- module-level fixtures -----------------------------------------------------------------------


@pytest.fixture()
def expected_elements() -> list[Text]:
    return [
        Title("These are a few of my favorite things:"),
        ListItem("Parrots"),
        ListItem("Hockey"),
        Text("Analysis"),
        NarrativeText("This is my first thought. This is my second thought."),
        NarrativeText("This is my third thought."),
        Text("2023"),
        Address("DOYLESTOWN, PA 18901"),
    ]


@pytest.fixture()
def expected_emphasized_text_contents() -> list[str]:
    return ["bold", "italic", "bold-italic", "bold-italic"]


@pytest.fixture()
def expected_emphasized_text_tags() -> list[str]:
    return ["b", "i", "b", "i"]


@pytest.fixture()
def expected_emphasized_texts():
    return [
        {"text": "bold", "tag": "b"},
        {"text": "italic", "tag": "i"},
        {"text": "bold-italic", "tag": "b"},
        {"text": "bold-italic", "tag": "i"},
    ]


@pytest.fixture()
def mock_document():
    document = docx.Document()

    document.add_paragraph("These are a few of my favorite things:", style="Heading 1")
    # NOTE(robinson) - this should get picked up as a list item due to the •
    document.add_paragraph("• Parrots", style="Normal")
    # NOTE(robinson) - this should get dropped because it's empty
    document.add_paragraph("• ", style="Normal")
    document.add_paragraph("Hockey", style="List Bullet")
    # NOTE(robinson) - this should get dropped because it's empty
    document.add_paragraph("", style="List Bullet")
    # NOTE(robinson) - this should get picked up as a title
    document.add_paragraph("Analysis", style="Normal")
    # NOTE(robinson) - this should get dropped because it is empty
    document.add_paragraph("", style="Normal")
    # NOTE(robinson) - this should get picked up as a narrative text
    document.add_paragraph("This is my first thought. This is my second thought.", style="Normal")
    document.add_paragraph("This is my third thought.", style="Body Text")
    # NOTE(robinson) - this should just be regular text
    document.add_paragraph("2023")
    # NOTE(robinson) - this should be an address
    document.add_paragraph("DOYLESTOWN, PA 18901")

    return document


@pytest.fixture()
def mock_document_file_path(mock_document: Document, tmp_path: pathlib.Path) -> str:
    filename = str(tmp_path / "mock_document.docx")
    mock_document.save(filename)
    return filename


@pytest.fixture()
def opts_args() -> dict[str, Any]:
    """All default arguments for `DocxPartitionerOptions`.

    Individual argument values can be changed to suit each test. Makes construction of opts more
    compact for testing purposes.
    """
    return {
        "file": None,
        "file_path": None,
        "include_page_breaks": True,
        "infer_table_structure": True,
        "strategy": None,
    }


# ================================================================================================
# ISOLATED UNIT TESTS
# ================================================================================================
# These test components used by `partition_docx()` in isolation such that all edge cases can be
# exercised.
# ================================================================================================


class DescribeDocxPartitionerOptions:
    """Unit-test suite for `unstructured.partition.docx.DocxPartitionerOptions` objects."""

    # -- .load() ---------------------------------

    def it_provides_a_validating_constructor(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = example_doc_path("simple.docx")

        opts = DocxPartitionerOptions.load(**opts_args)

        assert isinstance(opts, DocxPartitionerOptions)

    def and_it_raises_when_options_are_not_valid(self, opts_args: dict[str, Any]):
        with pytest.raises(ValueError, match="no DOCX document specified, "):
            DocxPartitionerOptions.load(**opts_args)

    # -- .document -------------------------------

    def it_loads_the_docx_document(
        self,
        request: FixtureRequest,
        opts_args: dict[str, Any],
    ):
        document_ = instance_mock(request, Document)
        docx_Document_ = function_mock(
            request, "unstructured.partition.docx.docx.Document", return_value=document_
        )
        _docx_file_prop_ = property_mock(
            request, DocxPartitionerOptions, "_docx_file", return_value="abcde.docx"
        )
        opts = DocxPartitionerOptions(**opts_args)

        document = opts.document

        _docx_file_prop_.assert_called_once_with()
        docx_Document_.assert_called_once_with("abcde.docx")
        assert document is document_

    # -- .include_page_breaks --------------------

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_emit_PageBreak_elements_as_part_of_the_output_element_stream(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["include_page_breaks"] = arg_value
        opts = DocxPartitionerOptions(**opts_args)

        assert opts.include_page_breaks is arg_value

    # -- .infer_table_structure ------------------

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_include_text_as_html_in_Table_metadata(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["infer_table_structure"] = arg_value
        opts = DocxPartitionerOptions(**opts_args)

        assert opts.infer_table_structure is arg_value

    # -- .increment_page_number() ----------------

    def it_generates_a_PageBreak_element_when_the_page_number_is_incremented(
        self, opts_args: dict[str, Any]
    ):
        opts = DocxPartitionerOptions(**opts_args)

        page_break_iter = opts.increment_page_number()

        assert isinstance(next(page_break_iter, None), PageBreak)
        assert opts.page_number == 2
        with pytest.raises(StopIteration):
            next(page_break_iter)

    def but_it_does_not_generate_a_PageBreak_element_when_include_page_breaks_option_is_off(
        self, opts_args: dict[str, Any]
    ):
        opts_args["include_page_breaks"] = False
        opts = DocxPartitionerOptions(**opts_args)

        page_break_iter = opts.increment_page_number()

        with pytest.raises(StopIteration):
            next(page_break_iter)
        assert opts.page_number == 2

    # -- .last_modified --------------------------

    def it_gets_last_modified_from_the_filesystem_when_file_path_is_provided(
        self, opts_args: dict[str, Any], get_last_modified_date_: Mock
    ):
        opts_args["file_path"] = "a/b/document.docx"
        get_last_modified_date_.return_value = "2024-04-02T20:32:35"
        opts = DocxPartitionerOptions(**opts_args)
        opts.document = docx.Document()
        opts.document.core_properties._element.remove(
            opts.document.core_properties._element.find(qn("dcterms:modified"))
        )

        last_modified = opts.last_modified

        get_last_modified_date_.assert_called_once_with("a/b/document.docx")
        assert last_modified == "2024-04-02T20:32:35"

    def but_it_falls_back_to_None_for_the_last_modified_date_when_no_file_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        opts = DocxPartitionerOptions(**opts_args)
        opts.document = docx.Document()
        opts.document.core_properties._element.remove(
            opts.document.core_properties._element.find(qn("dcterms:modified"))
        )

        assert opts.last_modified is None

    # -- .metadata_file_path ---------------------

    @pytest.mark.parametrize("file_path", ["u/v/w.docx", None])
    def it_uses_the_file_path_argument_when_provided(
        self, file_path: str | None, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = file_path
        opts = DocxPartitionerOptions(**opts_args)

        assert opts.metadata_file_path == file_path

    # -- ._metadata_page_number ------------------

    @pytest.mark.parametrize(
        ("page_count", "document_contains_pagebreaks", "expected_value"),
        [(7, True, 7), (1, False, None)],
    )
    def it_reports_None_when_no_rendered_page_breaks_are_found_in_document(
        self,
        request: FixtureRequest,
        opts_args: dict[str, Any],
        page_count: int,
        document_contains_pagebreaks: bool,
        expected_value: int | None,
    ):
        _document_contains_pagebreaks_prop_ = property_mock(
            request,
            DocxPartitionerOptions,
            "_document_contains_pagebreaks",
            return_value=document_contains_pagebreaks,
        )
        opts = DocxPartitionerOptions(**opts_args)
        opts._page_counter = page_count

        metadata_page_number = opts.metadata_page_number

        _document_contains_pagebreaks_prop_.assert_called_once_with()
        assert metadata_page_number is expected_value

    # -- .page_number ----------------------------

    def it_keeps_track_of_the_page_number(self, opts_args: dict[str, Any]):
        """In DOCX, page-number is the slide number."""
        opts = DocxPartitionerOptions(**opts_args)

        assert opts.page_number == 1
        list(opts.increment_page_number())
        assert opts.page_number == 2
        list(opts.increment_page_number())
        assert opts.page_number == 3

    def it_assigns_the_correct_page_number_when_starting_page_number_is_given(
        self, opts_args: dict[str, Any]
    ):
        opts = DocxPartitionerOptions(**opts_args, starting_page_number=3)

        assert opts.page_number == 3
        list(opts.increment_page_number())
        assert opts.page_number == 4

    # -- .strategy -------------------------------

    @pytest.mark.parametrize(
        ("arg_value", "expected_value"),
        [(None, "hi_res"), (PartitionStrategy.FAST, "fast"), (PartitionStrategy.HI_RES, "hi_res")],
    )
    def it_knows_which_partitioning_strategy_to_use(
        self, opts_args: dict[str, Any], arg_value: str, expected_value: str
    ):
        opts_args["strategy"] = arg_value
        opts = DocxPartitionerOptions(**opts_args)

        assert opts.strategy == expected_value

    # -- ._document_contains_pagebreaks ----------

    @pytest.mark.parametrize(
        ("file_name", "expected_value"), [("page-breaks.docx", True), ("teams_chat.docx", False)]
    )
    def it_knows_whether_the_document_contains_page_breaks(
        self, opts_args: dict[str, Any], file_name: str, expected_value: bool
    ):
        opts_args["file_path"] = example_doc_path(file_name)
        opts = DocxPartitionerOptions(**opts_args)

        assert opts._document_contains_pagebreaks is expected_value

    # -- ._docx_file -----------------------------

    def it_uses_the_path_to_open_the_presentation_when_file_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = "l/m/n.docx"
        opts = DocxPartitionerOptions(**opts_args)

        assert opts._docx_file == "l/m/n.docx"

    def and_it_uses_a_SpooledTemporaryFile_directly(self, opts_args: dict[str, Any]):
        with tempfile.SpooledTemporaryFile() as spooled_temp_file:
            spooled_temp_file.write(b"abcdefg")
            opts_args["file"] = spooled_temp_file
            opts = DocxPartitionerOptions(**opts_args)

            docx_file = opts._docx_file

            assert docx_file is spooled_temp_file
            assert docx_file.read() == b"abcdefg"

    def and_it_uses_the_provided_file_directly_when_not_a_SpooledTemporaryFile(
        self, opts_args: dict[str, Any]
    ):
        file = io.BytesIO(b"abcdefg")
        opts_args["file"] = file
        opts = DocxPartitionerOptions(**opts_args)

        docx_file = opts._docx_file

        assert docx_file is file
        assert isinstance(docx_file, io.BytesIO)
        assert docx_file.getvalue() == b"abcdefg"

    # -- ._validate() ----------------------------

    def it_raises_when_no_file_exists_at_file_path(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = "l/m/n.docx"
        with pytest.raises(FileNotFoundError, match="no such file or directory: 'l/m/n.docx'"):
            DocxPartitionerOptions.load(**opts_args)

    def and_it_raises_when_the_file_at_file_path_is_not_a_ZIP_archive(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path("simple.doc")
        with pytest.raises(ValueError, match=r"not a ZIP archive \(so not a DOCX file\): "):
            DocxPartitionerOptions.load(**opts_args)

    def and_it_raises_when_the_file_like_object_is_not_a_ZIP_archive(
        self, opts_args: dict[str, Any]
    ):
        with open(example_doc_path("simple.doc"), "rb") as f:
            opts_args["file"] = f
            with pytest.raises(ValueError, match=r"not a ZIP archive \(so not a DOCX file\): "):
                DocxPartitionerOptions.load(**opts_args)

    def and_it_raises_when_neither_a_file_path_or_file_is_provided(self, opts_args: dict[str, Any]):
        with pytest.raises(ValueError, match="no DOCX document specified, either `filename` or "):
            DocxPartitionerOptions.load(**opts_args)

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest) -> Mock:
        return function_mock(request, "unstructured.partition.docx.get_last_modified_date")


class Describe_DocxPartitioner:
    """Unit-test suite for `unstructured.partition.docx._DocxPartitioner`."""

    # -- table behaviors -------------------------------------------------------------------------

    def it_can_convert_a_table_to_html(self, opts_args: dict[str, Any]):
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[0]

        assert _DocxPartitioner(opts)._convert_table_to_html(table) == (
            "<table>"
            "<tr><td>Header Col 1</td><td>Header Col 2</td></tr>"
            "<tr><td>Lorem ipsum</td><td>A link example</td></tr>"
            "</table>"
        )

    def and_it_can_convert_a_nested_table_to_html(self, opts_args: dict[str, Any]):
        """
        Fixture table is:

            +---+-------------+---+
            | a |     >b<     | c |
            +---+-------------+---+
            |   | +-----+---+ |   |
            |   | |  e  | f | |   |
            | d | +-----+---+ | i |
            |   | | g&t | h | |   |
            |   | +-----+---+ |   |
            +---+-------------+---+
            | j |      k      | l |
            +---+-------------+---+
        """
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[1]

        # -- re.sub() strips out the extra padding inserted by tabulate --
        html = re.sub(r" +<", "<", _DocxPartitioner(opts)._convert_table_to_html(table))

        assert html == (
            "<table>"
            "<tr><td>a</td><td>&gt;b&lt;</td><td>c</td></tr>"
            "<tr><td>d</td><td>e f g&amp;t h</td><td>i</td></tr>"
            "<tr><td>j</td><td>k</td><td>l</td></tr>"
            "</table>"
        )

    def it_can_convert_a_table_to_plain_text(self, opts_args: dict[str, Any]):
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[0]

        assert " ".join(_DocxPartitioner(opts)._iter_table_texts(table)) == (
            "Header Col 1 Header Col 2 Lorem ipsum A link example"
        )

    def and_it_can_convert_a_nested_table_to_plain_text(self, opts_args: dict[str, Any]):
        """
        Fixture table is:

            +---+-------------+---+
            | a |     >b<     | c |
            +---+-------------+---+
            |   | +-----+---+ |   |
            |   | |  e  | f | |   |
            | d | +-----+---+ | i |
            |   | | g&t | h | |   |
            |   | +-----+---+ |   |
            +---+-------------+---+
            | j |      k      | l |
            +---+-------------+---+
        """
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[1]

        assert " ".join(_DocxPartitioner(opts)._iter_table_texts(table)) == (
            "a >b< c d e f g&t h i j k l"
        )

    def but_the_text_of_a_merged_cell_appears_only_once(self, opts_args: dict[str, Any]):
        """
        Fixture table is:

            +---+-------+
            | a | b     |
            |   +---+---+
            |   | c | d |
            +---+---+   |
            | e     |   |
            +-------+---+
        """
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[2]
        assert " ".join(_DocxPartitioner(opts)._iter_table_texts(table)) == "a b c d e"

    def and_the_html_of_a_merged_cell_carries_colspan_and_rowspan_instead_of_repeating_text(
        self, opts_args: dict[str, Any]
    ):
        """
        Fixture table is:

            +---+-------+
            | a | b     |
            |   +---+---+
            |   | c | d |
            +---+---+   |
            | e     |   |
            +-------+---+
        """
        opts = DocxPartitionerOptions(**opts_args)
        table = docx.Document(example_doc_path("docx-tables.docx")).tables[2]

        assert _DocxPartitioner(opts)._convert_table_to_html(table) == (
            "<table>"
            '<tr><td rowspan="2">a</td><td colspan="2">b</td></tr>'
            '<tr><td>c</td><td rowspan="2">d</td></tr>'
            '<tr><td colspan="2">e</td></tr>'
            "</table>"
        )

    def it_can_partition_tables_with_incomplete_rows(self):
        """DOCX permits table rows to start late and end early.

        It is relatively rare in the wild, but DOCX tables are unique (as far as I know) in that
        they allow rows to start late, like in column 3, and end early, like the last cell is in
        column 5 of a 7 column table.

        A practical example might look like this:

                       +------+------+
                       | East | West |
            +----------+------+------+
            | Started  |  25  |  32  |
            +----------+------+------+
            | Finished |  17  |  21  |
            +----------+------+------+
        """
        elements = iter(partition_docx(example_doc_path("tables-with-incomplete-rows.docx")))

        e = next(elements)
        assert e.text.startswith("Example of DOCX table ")
        # --
        # ┌───┬───┐
        # │ a │ b │
        # ├───┼───┤
        # │ c │ d │
        # └───┴───┘
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "a b c d"
        assert e.metadata.text_as_html == (
            "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>"
        )
        # --
        # ┌───┐
        # │ a │
        # ├───┼───┐
        # │ b │ c │
        # └───┴───┘
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "a b c", f"actual {e.text=}"
        assert e.metadata.text_as_html == (
            "<table><tr><td>a</td><td/></tr><tr><td>b</td><td>c</td></tr></table>"
        ), f"actual {e.metadata.text_as_html=}"
        # --
        # ┌───────┐
        # │   a   │
        # ├───┬───┼───┐
        # │ b │ c │ d │
        # └───┴───┴───┘
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "a b c d", f"actual {e.text=}"
        assert e.metadata.text_as_html == (
            "<table>"
            '<tr><td colspan="2">a</td><td/></tr>'
            "<tr><td>b</td><td>c</td><td>d</td></tr>"
            "</table>"
        ), f"actual {e.metadata.text_as_html=}"
        # --
        # ┌───┬───┐
        # │   │ b │
        # │ a ├───┼───┐
        # │   │ c │ d │
        # └───┴───┴───┘
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "a b c d", f"actual {e.text=}"
        assert e.metadata.text_as_html == (
            "<table>"
            '<tr><td rowspan="2">a</td><td>b</td><td/></tr>'
            "<tr><td>c</td><td>d</td></tr>"
            "</table>"
        ), f"actual {e.metadata.text_as_html=}"
        # -- late-start, early-end, and >2 rows vertical span --
        # ┌───────┬───┬───┐
        # │   a   │ b │ c │
        # └───┬───┴───┼───┘
        #     │   d   │
        # ┌───┤       ├───┐
        # │ e │       │ f │
        # └───┤       ├───┘
        #     │       │
        #     └───────┘
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "a b c d e f", f"actual {e.text=}"
        assert e.metadata.text_as_html == (
            "<table>"
            '<tr><td colspan="2">a</td><td>b</td><td>c</td></tr>'
            '<tr><td/><td colspan="2" rowspan="3">d</td><td/></tr>'
            "<tr><td>e</td><td>f</td></tr>"
            "<tr><td/><td/></tr>"
            "</table>"
        ), f"actual {e.metadata.text_as_html=}"
        # --
        # -- The table from the specimen file we received with the bug report. --
        e = next(elements)
        assert type(e).__name__ == "Table"
        assert e.text == "Data More Dato WTF? Strange Format", f"actual {e.text=}"
        assert e.metadata.text_as_html == (
            "<table>"
            '<tr><td colspan="2" rowspan="3">Data</td><td/></tr>'
            "<tr><td/></tr>"
            "<tr><td/></tr>"
            "<tr><td/><td>More</td><td/></tr>"
            "<tr><td>Dato</td><td/></tr>"
            '<tr><td colspan="2">WTF?</td><td/></tr>'
            '<tr><td colspan="2">Strange</td><td/></tr>'
            '<tr><td/><td colspan="2">Format</td></tr>'
            "</table>"
        ), f"actual {e.metadata.text_as_html=}"

    # -- page-break behaviors --------------------------------------------------------------------

    def it_places_page_breaks_precisely_where_they_occur(self, opts_args: dict[str, Any]):
        """Page-break behavior has some subtleties.

        * A hard page-break does not generate a PageBreak element (because that would double-count
          it). Word inserts a rendered page-break for the hard break at the effective location.
        * A (rendered) page-break mid-paragraph produces two elements, like `Text, PageBreak, Text`,
          so each Text (subclass) element gets the right page-number.
        * A rendered page-break mid-hyperlink produces two text elements, but the hyperlink itself
          is not split; the entire hyperlink goes on the page where the hyperlink starts, even
          though some of its text appears on the following page. The rest of the paragraph, after
          the hyperlink, appears on the following page.
        * Odd and even-page section starts can lead to two page-breaks, like an odd-page section
          start could go from page 3 to page 5 because 5 is the next odd page.
        """

        def str_repr(e: Element) -> str:
            """A more detailed `repr()` to aid debugging when assertion fails."""
            return f"{e.__class__.__name__}('{e}')"

        opts_args["file_path"] = example_doc_path("page-breaks.docx")
        opts = DocxPartitionerOptions(**opts_args)
        expected = [
            # -- page 1 --
            NarrativeText(
                "First page, tab here:\t"
                "followed by line-break here:\n"
                "here:\n"
                "and here:\n"
                "no-break hyphen here:-"
                "and hard page-break here>>"
            ),
            PageBreak(""),
            # -- page 2 --
            NarrativeText(
                "<<Text on second page. The font is big so it breaks onto third page--"
                "------------------here-->> <<but break falls inside link so text stays"
                " together."
            ),
            PageBreak(""),
            # -- page 3 --
            Text("Continuous section break here>>"),
            NarrativeText("<<followed by text on same page"),
            Text("Odd-page section break here>>"),
            PageBreak(""),
            # -- page 4 --
            PageBreak(""),
            # -- page 5 --
            NarrativeText("<<producing two page-breaks to get from page-3 to page-5."),
            NarrativeText(
                'Then text gets big again so a "natural" rendered page break happens again here>> '
            ),
            PageBreak(""),
            # -- page 6 --
            Text("<<and then more text proceeds."),
        ]

        elements = _DocxPartitioner.iter_document_elements(opts)

        for idx, e in enumerate(elements):
            assert e == expected[idx], (
                f"\n\nExpected: {str_repr(expected[idx])}"
                # --
                f"\n\nGot:      {str_repr(e)}\n"
            )

    # -- header/footer behaviors -----------------------------------------------------------------

    def it_includes_table_cell_text_in_Header_text(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = example_doc_path("docx-hdrftr.docx")
        opts = DocxPartitionerOptions(**opts_args)
        partitioner = _DocxPartitioner(opts)
        section = partitioner._document.sections[0]

        header_iter = partitioner._iter_section_headers(section)

        element = next(header_iter)
        assert element.text == "First header para\nTable cell1 Table cell2\nLast header para"

    def it_includes_table_cell_text_in_Footer_text(self, opts_args: dict[str, Any]):
        """This case also verifies nested-table and merged-cell behaviors."""
        opts_args["file_path"] = example_doc_path("docx-hdrftr.docx")
        opts = DocxPartitionerOptions(**opts_args)
        partitioner = _DocxPartitioner(opts)
        section = partitioner._document.sections[0]

        footer_iter = partitioner._iter_section_footers(section)

        element = next(footer_iter)
        assert element.text == "para1\ncell1 a b c d e f\npara2"

    def it_traverses_document_blocks_once_for_many_sections(
        self, opts_args: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ):
        """Partitioning avoids the per-section full-prefix scans in python-docx."""
        document = docx.Document()
        expected_texts: list[str] = []
        for section_idx in range(25):
            text = f"section-{section_idx}"
            document.add_paragraph(text)
            expected_texts.append(text)
            if section_idx < 24:
                document.add_section(WD_SECTION.CONTINUOUS)

        file = io.BytesIO()
        document.save(file)
        file.seek(0)
        opts_args["file"] = file

        def fail_on_section_scan(_self: Section) -> Iterator[Paragraph]:
            raise AssertionError("partitioner must not scan each section from document start")

        monkeypatch.setattr(Section, "iter_inner_content", fail_on_section_scan)

        elements = list(
            _DocxPartitioner.iter_document_elements(DocxPartitionerOptions(**opts_args))
        )

        assert [element.text for element in elements] == expected_texts

    def it_partitions_a_document_without_a_body_level_sectPr(self, opts_args: dict[str, Any]):
        """A paragraph-level final section boundary does not require a body-level sentinel."""
        document = docx.Document()
        document.sections[0].header.paragraphs[0].text = "Header"
        document.sections[0].footer.paragraphs[0].text = "Footer"
        paragraph = document.add_paragraph("Body")
        paragraph._p.get_or_add_pPr().append(document._element.body.sectPr)

        file = io.BytesIO()
        document.save(file)
        file.seek(0)
        opts_args["file"] = file

        elements = list(
            _DocxPartitioner.iter_document_elements(DocxPartitionerOptions(**opts_args))
        )

        assert [element.text for element in elements] == ["Header", "Body", "Footer"]


def test_partition_docx_skips_a_header_whose_relationship_is_missing(
    caplog: pytest.LogCaptureFixture,
):
    """A dangling header `r:id` must not abort partitioning with a raw `KeyError`.

    The body content is still returned and a warning records the dropped header.
    """
    document = docx.Document()
    document.add_paragraph("Body")
    sectPr = document.sections[0]._sectPr
    headerReference = sectPr.makeelement(qn("w:headerReference"), {})
    headerReference.set(qn("r:id"), "rIdDoesNotExist")
    headerReference.set(qn("w:type"), "default")
    sectPr.insert(0, headerReference)

    file = io.BytesIO()
    document.save(file)
    file.seek(0)

    with caplog.at_level(logging.WARNING):
        elements = partition_docx(file=file)

    assert [element.text for element in elements] == ["Body"]
    assert "unresolved relationship id" in caplog.text


def test_partition_docx_skips_malformed_row_cells():
    """Test that partition_docx does not crash on a DOCX with malformed/merged table rows."""
    elements = partition_docx(example_doc_path("grid_offset_error.docx"))

    assert isinstance(elements, list)
    assert all(hasattr(el, "text") for el in elements)
    assert any(el.text.strip() for el in elements), "Expected some non-empty extracted text"


def test_partition_docx_very_long_vertical_merge_keeps_every_row(tmp_path):
    """A vertically merged cell spanning ~1500 rows must not lose the rows after ~1000.

    python-docx resolves each `vMerge="continue"` cell by recursing to the cell above it, one
    stack frame per merged row, so `row.cells` used to raise RecursionError inside
    `_convert_table_to_html` on a long merge. The guard swallowed it and emitted empty cells,
    silently dropping the remaining rows from `text_as_html` (the plain `Table.text` was never
    affected). The grid walk now resolves the merge iteratively.
    """
    n_rows = 1500
    document = docx.Document()
    table = document.add_table(rows=n_rows, cols=2)
    for i, row in enumerate(table.rows):
        row.cells[1].text = f"side-{i}"
    table.cell(0, 0).text = "MERGEDHEAD"

    # -- merge column 0 across all rows via raw XML; python-docx's own merge helpers walk the
    # -- span with the same recursion this regression is about --
    for i, row in enumerate(table.rows):
        tc = row._tr.tc_lst[0]
        vmerge = parse_xml(
            f'<w:vMerge {nsdecls("w")} w:val="restart"/>'
            if i == 0
            else f"<w:vMerge {nsdecls('w')}/>"
        )
        tc.get_or_add_tcPr().append(vmerge)

    docx_path = tmp_path / "long-vmerge.docx"
    document.save(str(docx_path))

    elements = partition_docx(str(docx_path), infer_table_structure=True)
    table_element = next(e for e in elements if isinstance(e, Table))

    html = table_element.metadata.text_as_html
    assert html is not None
    assert html.count('rowspan="1500"') == 1
    assert html.count("MERGEDHEAD") == 1
    # -- check exact ordered side-cell values, not substrings ("side-1" also matches side-10) --
    side_cells = [
        c.strip()
        for c in re.findall(r"<td[^>]*>(.*?)</td>", html, re.DOTALL)
        if c.strip().startswith("side-")
    ]
    assert side_cells == [f"side-{i}" for i in range(n_rows)]


def test_partition_docx_vmerge_origin_not_reused_across_column_gap(tmp_path):
    """A vMerge origin must not survive a row that omits its column (gridBefore/After).

    A resume cell (vMerge="continue") with no origin in the immediately preceding row is
    malformed; it must emit an empty position (like the plain-text walkers), never a stale
    origin from rows above and never its own text.
    """
    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "OLD"
    table.cell(0, 1).text = "A0"
    table.cell(1, 1).text = "MID"
    table.cell(2, 0).text = "CURRENT"
    table.cell(2, 1).text = "A2"
    # -- row 0 col 0 is the merge origin; row 2 col 0 is an orphan continuation --
    table.rows[0]._tr.tc_lst[0].get_or_add_tcPr().append(
        parse_xml(f'<w:vMerge {nsdecls("w")} w:val="restart"/>')
    )
    table.rows[2]._tr.tc_lst[0].get_or_add_tcPr().append(parse_xml(f"<w:vMerge {nsdecls('w')}/>"))
    # -- row 1 omits column 0 (leading gap) --
    tr1 = table.rows[1]._tr
    tr1.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="1"/>'))
    tr1.remove(tr1.tc_lst[0])
    docx_path = tmp_path / "gap.docx"
    document.save(str(docx_path))
    elements = partition_docx(str(docx_path), infer_table_structure=True)
    html = next(e for e in elements if isinstance(e, Table)).metadata.text_as_html
    # -- The orphan continuation must not reuse the stale "OLD" origin (the regression),
    # -- and must not surface its own text either: the plain-text and emphasis walkers skip
    # -- every vMerge="continue" tc, so HTML emits an empty position to stay consistent.
    assert html.count("OLD") == 1
    assert "CURRENT" not in html
    # -- third row first cell is empty (self-closing <td/>); the row still has both positions --
    assert re.search(r"<tr><td\s*/><td>A2</td></tr>", html)


def test_partition_docx_unresolved_spanned_continuation_clears_stale_origins(tmp_path):
    """An unresolved multi-column continuation must not leave a stale origin behind.

    A `vMerge="continue"` cell spanning several grid columns whose starting column has
    no origin is malformed: it emits blanks for every covered column. Those columns
    must all have their tracked origins cleared, otherwise a later orphan continuation
    in one of them resolves to text from several rows above. This is the multi-column
    extension of the single-column gap case in
    `test_partition_docx_vmerge_origin_not_reused_across_column_gap`.
    """
    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    # -- set texts while cells are addressable via the grid API --
    table.cell(0, 0).text = "OLD"
    table.cell(0, 1).text = "A0"
    table.cell(1, 0).text = "B0"
    table.cell(1, 1).text = "B1"
    table.cell(2, 0).text = "SHOULD_NOT_APPEAR"
    table.cell(2, 1).text = "A2"

    # -- row 0 omits col0 (gridBefore=1); its remaining tc holds OLD and starts a merge. --
    r0 = table.rows[0]._tr
    r0.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="1"/>'))
    r0.remove(r0.tc_lst[1])
    r0.tc_lst[0].get_or_add_tcPr().append(parse_xml(f'<w:vMerge {nsdecls("w")} w:val="restart"/>'))

    # -- row 1 is a two-column continuation (gridSpan=2) starting at col0, which has no
    # -- origin; col1 still holds the OLD origin. Both columns must be cleared. --
    r1 = table.rows[1]._tr
    r1.tc_lst[0].get_or_add_tcPr().append(parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="2"/>'))
    r1.tc_lst[0].get_or_add_tcPr().append(parse_xml(f"<w:vMerge {nsdecls('w')}/>"))
    r1.remove(r1.tc_lst[1])

    # -- row 2 omits col0; its col1 continuation has no fresh origin and must not get OLD. --
    r2 = table.rows[2]._tr
    r2.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="1"/>'))
    r2.remove(r2.tc_lst[1])
    r2.tc_lst[0].get_or_add_tcPr().append(parse_xml(f"<w:vMerge {nsdecls('w')}/>"))

    docx_path = tmp_path / "spanned-orphan.docx"
    document.save(str(docx_path))
    elements = partition_docx(str(docx_path), infer_table_structure=True)
    html = next(e for e in elements if isinstance(e, Table)).metadata.text_as_html
    # -- OLD appears only once, in its origin row; the later orphan continuation is blank. --
    assert html.count("OLD") == 1
    assert "SHOULD_NOT_APPEAR" not in html


def test_partition_docx_resolved_spanned_continuation_clears_stale_origins(tmp_path):
    """A resolved multi-column continuation must update every covered column's origin.

    A `vMerge="continue"` cell spanning several grid columns whose starting column DOES
    have an origin emits that origin across its whole span. Every covered column must be
    tracked to that same origin: a non-starting column would otherwise keep an origin
    from several rows above, and a later orphan continuation there re-emits stale text.
    This is the resolved counterpart of
    `test_partition_docx_unresolved_spanned_continuation_clears_stale_origins`.
    """
    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    # -- set texts while cells are addressable via the grid API --
    table.cell(0, 0).text = "LEFT"
    table.cell(0, 1).text = "OLD"
    table.cell(1, 0).text = "B0"
    table.cell(1, 1).text = "B1"
    table.cell(2, 0).text = "C0"
    table.cell(2, 1).text = "C1"

    # -- row 0: col0 and col1 each start their own vertical merge (LEFT and OLD). --
    r0 = table.rows[0]._tr
    r0.tc_lst[0].get_or_add_tcPr().append(parse_xml(f'<w:vMerge {nsdecls("w")} w:val="restart"/>'))
    r0.tc_lst[1].get_or_add_tcPr().append(parse_xml(f'<w:vMerge {nsdecls("w")} w:val="restart"/>'))

    # -- row 1: one tc spanning both columns (gridSpan=2), a continuation starting at
    # -- col0. col0 has origin LEFT, so this is RESOLVED and emits LEFT in both positions;
    # -- both columns must now track LEFT, not leave col1 pointing at the older OLD. --
    r1 = table.rows[1]._tr
    r1.tc_lst[0].get_or_add_tcPr().append(parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="2"/>'))
    r1.tc_lst[0].get_or_add_tcPr().append(parse_xml(f"<w:vMerge {nsdecls('w')}/>"))
    r1.remove(r1.tc_lst[1])

    # -- row 2 omits col0; its col1 continuation must not pick up the stale OLD. --
    r2 = table.rows[2]._tr
    r2.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="1"/>'))
    r2.remove(r2.tc_lst[1])
    r2.tc_lst[0].get_or_add_tcPr().append(parse_xml(f"<w:vMerge {nsdecls('w')}/>"))

    docx_path = tmp_path / "resolved-spanned.docx"
    document.save(str(docx_path))
    elements = partition_docx(str(docx_path), infer_table_structure=True)
    html = next(e for e in elements if isinstance(e, Table)).metadata.text_as_html
    # -- OLD appears only in its own origin row; the later continuation is blank. --
    assert html.count("OLD") == 1
    # -- row 1 emits LEFT across both spanned columns; row 2's col1 is an empty position. --
    assert html.count("LEFT") == 2
    assert re.search(r"<tr><td\s*/></tr>", html)


def test_row_grid_width_normalizes_nonpositive_grid_span():
    """_row_grid_width must charge the same positions the HTML iterator emits.

    A gridSpan of 0 or less still expands to one position in iter_row_cells, so the
    budget guard must count one position too; otherwise many such cells bypass
    DOCX_TABLE_MAX_CELLS.
    """
    document = docx.Document()
    table = document.add_table(rows=1, cols=1)
    tc = table.rows[0]._tr.tc_lst[0]
    tc_pr = tc.get_or_add_tcPr()
    tc_pr.append(parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="0"/>'))
    assert _row_grid_width(table.rows[0]) == 1
    # -- select the property by qualified name, not by child index, so the test
    # -- cannot silently mutate a different tcPr child if the XML layout changes. --
    (grid_span,) = tc_pr.findall(qn("w:gridSpan"))
    grid_span.set(qn("w:val"), "-2")
    assert grid_span.get(qn("w:val")) == "-2"
    assert _row_grid_width(table.rows[0]) == 1


def _build_oversized_text_docx(size_bytes: int = 11 * 1024 * 1024) -> io.BytesIO:
    """Build an in-memory DOCX whose body contains a single XML text node larger than 10 MB."""
    import zipfile

    base_buf = io.BytesIO()
    doc = docx.Document()
    doc.add_paragraph("PLACEHOLDER")
    doc.save(base_buf)
    base_buf.seek(0)

    out_buf = io.BytesIO()
    payload = b"A" * size_bytes
    with (
        zipfile.ZipFile(base_buf, "r") as zin,
        zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                data = data.replace(b"PLACEHOLDER", payload)
            zout.writestr(item, data)
    out_buf.seek(0)
    return out_buf


def test_partition_docx_oversized_xml_node_requires_huge_tree_opt_in(
    monkeypatch: pytest.MonkeyPatch,
):
    from lxml import etree

    monkeypatch.delenv("UNSTRUCTURED_DOCX_HUGE_TREE", raising=False)
    oversized = _build_oversized_text_docx()
    with pytest.raises(etree.XMLSyntaxError) as exc_info:
        partition_docx(file=oversized)
    assert any(
        "UNSTRUCTURED_DOCX_HUGE_TREE=1" in note for note in getattr(exc_info.value, "__notes__", [])
    )


def test_partition_docx_oversized_xml_node_succeeds_with_huge_tree_and_restores_parser(
    monkeypatch: pytest.MonkeyPatch,
):
    from lxml import etree

    size_bytes = 11 * 1024 * 1024
    oversized = _build_oversized_text_docx(size_bytes)
    monkeypatch.setenv("UNSTRUCTURED_DOCX_HUGE_TREE", "1")
    elements = partition_docx(file=oversized)
    assert len(elements) == 1
    assert len(elements[0].text) == size_bytes

    monkeypatch.delenv("UNSTRUCTURED_DOCX_HUGE_TREE", raising=False)
    oversized.seek(0)
    with pytest.raises(etree.XMLSyntaxError):
        partition_docx(file=oversized)


def _build_docx_with_text(text: str) -> io.BytesIO:
    """Build an in-memory DOCX with a single paragraph containing `text`."""
    buf = io.BytesIO()
    doc = docx.Document()
    doc.add_paragraph(text)
    doc.save(buf)
    buf.seek(0)
    return buf


def _build_malformed_docx() -> io.BytesIO:
    """Build an in-memory DOCX whose `word/document.xml` is malformed XML."""
    import zipfile

    base_buf = _build_docx_with_text("PLACEHOLDER")
    out_buf = io.BytesIO()
    with (
        zipfile.ZipFile(base_buf, "r") as zin,
        zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                data = b"<w:document><w:body><w:p>"
            zout.writestr(item, data)
    out_buf.seek(0)
    return out_buf


def test_partition_docx_malformed_xml_raises_without_huge_tree_note(
    monkeypatch: pytest.MonkeyPatch,
):
    from lxml import etree

    monkeypatch.delenv("UNSTRUCTURED_DOCX_HUGE_TREE", raising=False)
    with pytest.raises(etree.XMLSyntaxError) as exc_info:
        partition_docx(file=_build_malformed_docx())
    assert not any(
        "UNSTRUCTURED_DOCX_HUGE_TREE" in note for note in getattr(exc_info.value, "__notes__", [])
    )


def test_partition_docx_older_lxml_missing_err_resource_limit(
    monkeypatch: pytest.MonkeyPatch,
):
    from lxml import etree

    monkeypatch.delenv("UNSTRUCTURED_DOCX_HUGE_TREE", raising=False)
    monkeypatch.delattr(etree.ErrorTypes, "ERR_RESOURCE_LIMIT", raising=False)

    # Part A: malformed DOCX raises XMLSyntaxError (not AttributeError) without the note.
    with pytest.raises(etree.XMLSyntaxError) as exc_info:
        partition_docx(file=_build_malformed_docx())
    assert not any(
        "UNSTRUCTURED_DOCX_HUGE_TREE" in note for note in getattr(exc_info.value, "__notes__", [])
    )

    # Part B: older libxml2 resource-limit messages (with code=None) still get the note.
    valid_docx = _build_docx_with_text("ok")
    for message in ("huge text node", "AttValue length too long"):

        def raise_limit(_docx_file: Any, msg: str = message) -> Any:
            raise etree.XMLSyntaxError(msg, None, 1, 1)

        monkeypatch.setattr(docx, "Document", raise_limit)
        valid_docx.seek(0)
        with pytest.raises(etree.XMLSyntaxError) as exc_info:
            partition_docx(file=valid_docx)
        assert any(
            "UNSTRUCTURED_DOCX_HUGE_TREE=1" in note
            for note in getattr(exc_info.value, "__notes__", [])
        )

    # Part C: non-limit error with code=None does not false-positive on None == None.
    def raise_syntax(_docx_file: Any) -> Any:
        raise etree.XMLSyntaxError("Opening and ending tag mismatch", None, 1, 1)

    monkeypatch.setattr(docx, "Document", raise_syntax)
    valid_docx.seek(0)
    with pytest.raises(etree.XMLSyntaxError) as exc_info:
        partition_docx(file=valid_docx)
    assert not any(
        "UNSTRUCTURED_DOCX_HUGE_TREE" in note for note in getattr(exc_info.value, "__notes__", [])
    )


def test_partition_docx_default_path_does_not_serialize_concurrent_loads(
    monkeypatch: pytest.MonkeyPatch,
):
    # Test `_load_docx_document()` directly to isolate `_DOCX_PARSER_LOCK` from Python 3.11's
    # `functools.cached_property` class-level descriptor lock on `DocxPartitionerOptions.document`
    # and `_DocxPartitioner._document`.
    monkeypatch.delenv("UNSTRUCTURED_DOCX_HUGE_TREE", raising=False)
    doc1 = _build_docx_with_text("first")
    doc2 = _build_docx_with_text("second")

    real_document = docx.Document
    entered = threading.Event()
    release = threading.Event()
    call_lock = threading.Lock()
    held_first = False

    def blocked_first_document(docx_file: Any) -> Any:
        nonlocal held_first
        with call_lock:
            if not held_first:
                held_first = True
                should_block = True
            else:
                should_block = False
        if should_block:
            entered.set()
            release.wait(timeout=10)
        return real_document(docx_file)

    monkeypatch.setattr(docx, "Document", blocked_first_document)

    results_1: list[Document] = []
    errors_1: list[BaseException] = []
    results_2: list[Document] = []
    errors_2: list[BaseException] = []

    def run_first() -> None:
        try:
            results_1.append(_load_docx_document(doc1))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors_1.append(exc)

    def run_second() -> None:
        try:
            results_2.append(_load_docx_document(doc2))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors_2.append(exc)

    t1 = threading.Thread(target=run_first)
    t1.start()
    t2: threading.Thread | None = None
    try:
        assert entered.wait(timeout=5)
        t2 = threading.Thread(target=run_second)
        t2.start()
        t2.join(timeout=5)
        assert not t2.is_alive()
        assert errors_2 == []
        assert [p.text for p in results_2[0].paragraphs] == ["second"]
    finally:
        release.set()
        t1.join(timeout=10)
        if t2 is not None and t2.is_alive():
            t2.join(timeout=5)

    assert not t1.is_alive()
    assert errors_1 == []
    assert [p.text for p in results_1[0].paragraphs] == ["first"]


def test_partition_docx_huge_tree_restores_parser_on_error(
    monkeypatch: pytest.MonkeyPatch,
):
    from docx.oxml import parser as docx_oxml_parser
    from lxml import etree

    original_parser = docx_oxml_parser.oxml_parser
    monkeypatch.setenv("UNSTRUCTURED_DOCX_HUGE_TREE", "1")
    with pytest.raises(etree.XMLSyntaxError):
        partition_docx(file=_build_malformed_docx())
    assert docx_oxml_parser.oxml_parser is original_parser


def test_partition_docx_huge_tree_serializes_overlapping_opted_in_loads(
    monkeypatch: pytest.MonkeyPatch,
):
    from docx.oxml import parser as docx_oxml_parser

    from unstructured.partition import docx as docx_module

    original_parser = docx_oxml_parser.oxml_parser
    monkeypatch.setenv("UNSTRUCTURED_DOCX_HUGE_TREE", "1")
    doc1 = _build_docx_with_text("first")
    doc2 = _build_docx_with_text("second")

    real_lock = docx_module._DOCX_PARSER_LOCK
    second_waiting_on_lock = threading.Event()

    class _SignalingLock:
        def __init__(self, inner: threading.Lock) -> None:
            self._inner = inner
            self._meta_lock = threading.Lock()
            self._acquires = 0

        def __enter__(self) -> bool:
            with self._meta_lock:
                self._acquires += 1
                is_second = self._acquires == 2
            if is_second:
                second_waiting_on_lock.set()
            return self._inner.acquire()

        def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            self._inner.release()

    monkeypatch.setattr(docx_module, "_DOCX_PARSER_LOCK", _SignalingLock(real_lock))

    real_document = docx.Document
    first_entered = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    call_count = 0
    active = 0
    max_concurrent = 0
    saw_relaxed_parser: list[bool] = []

    def tracked_document(docx_file: Any) -> Any:
        nonlocal call_count, active, max_concurrent
        with state_lock:
            call_count += 1
            call_index = call_count
            active += 1
            max_concurrent = max(max_concurrent, active)
            saw_relaxed_parser.append(docx_oxml_parser.oxml_parser is not original_parser)
        try:
            if call_index == 1:
                first_entered.set()
                release_first.wait(timeout=10)
            else:
                second_entered.set()
            return real_document(docx_file)
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(docx, "Document", tracked_document)

    results_1: list[Document] = []
    errors_1: list[BaseException] = []
    results_2: list[Document] = []
    errors_2: list[BaseException] = []

    def run_first() -> None:
        try:
            results_1.append(_load_docx_document(doc1))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors_1.append(exc)

    def run_second() -> None:
        try:
            results_2.append(_load_docx_document(doc2))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors_2.append(exc)

    t1 = threading.Thread(target=run_first)
    t2 = threading.Thread(target=run_second)
    t1.start()
    try:
        assert first_entered.wait(timeout=5)
        t2.start()
        assert second_waiting_on_lock.wait(timeout=5)
        assert not second_entered.is_set()
    finally:
        release_first.set()
        t1.join(timeout=10)
        if t2.ident is not None:
            t2.join(timeout=10)

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert errors_1 == []
    assert errors_2 == []
    assert [p.text for p in results_1[0].paragraphs] == ["first"]
    assert [p.text for p in results_2[0].paragraphs] == ["second"]
    assert max_concurrent == 1
    assert saw_relaxed_parser == [True, True]
    assert docx_oxml_parser.oxml_parser is original_parser
