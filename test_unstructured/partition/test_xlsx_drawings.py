from __future__ import annotations

import io
import weakref
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import openpyxl
import pytest
from openpyxl.chart import BarChart, Reference

from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Element, ListItem, Table, Text
from unstructured.partition import xlsx
from unstructured.partition.xlsx import partition_xlsx

_NAMESPACES = (
    'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"'
    ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    ' xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"'
    ' xmlns:cx="http://schemas.microsoft.com/office/drawing/2014/chartex"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)
_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_TABLE = [["Branch", "Orders"], ["Kingston", 12], ["Dover", 14]]


def _paragraph(*lines: str, properties: str = "") -> str:
    runs = "<a:br/>".join(f"<a:r><a:rPr/><a:t>{line}</a:t></a:r>" for line in lines)
    return f"<a:p><a:pPr>{properties}</a:pPr>{runs}</a:p>"


def _shape(*paragraphs: str, hidden: bool = False) -> str:
    """A shape with a paragraph for each of `paragraphs`, which can be text or an `a:p`."""
    body = "".join(p if p.startswith("<a:p>") else _paragraph(p) for p in paragraphs)
    return (
        f'<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="2" name="TextBox 1" hidden="{int(hidden)}"/>'
        f"</xdr:nvSpPr><xdr:txBody><a:bodyPr/>{body}</xdr:txBody></xdr:sp>"
    )


def _group(*shapes: str) -> str:
    return f"<xdr:grpSp><xdr:nvGrpSpPr/>{''.join(shapes)}</xdr:grpSp>"


def _chart_frame(rel_id: str = "rId1", prefix: str = "c") -> str:
    return (
        "<xdr:graphicFrame><a:graphic><a:graphicData>"
        f'<{prefix}:chart r:id="{rel_id}"/></a:graphicData></a:graphic></xdr:graphicFrame>'
    )


def _at(row: int, content: str, column: int = 4) -> str:
    """Anchor `content` with its top-left corner in the cell at 1-based `row` and `column`."""
    return (
        f"<xdr:twoCellAnchor><xdr:from><xdr:col>{column - 1}</xdr:col><xdr:colOff>0</xdr:colOff>"
        f"<xdr:row>{row - 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>{content}"
        "<xdr:clientData/></xdr:twoCellAnchor>"
    )


def _drawing(*anchors: str) -> str:
    return f"<xdr:wsDr {_NAMESPACES}>{''.join(anchors)}</xdr:wsDr>"


def _chart(title: str = "", *axis_titles: str) -> str:
    """A chart part. Each title is the text typed in, or the XML of a `c:tx`."""

    def title_xml(text: str) -> str:
        rich = text if text.startswith("<") else f"<c:tx><c:rich>{_paragraph(text)}</c:rich></c:tx>"
        return f"<c:title>{rich}</c:title>"

    axes = "".join(f"<c:valAx>{title_xml(text)}</c:valAx>" for text in axis_titles)
    return (
        f"<c:chartSpace {_NAMESPACES}><c:chart>{title_xml(title) if title else ''}"
        f"<c:plotArea>{axes}</c:plotArea></c:chart></c:chartSpace>"
    )


def _rels(**targets: str) -> str:
    """A relationships part with a chart relationship for each id."""
    return (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="{rel_id}" Type="{_REL_TYPE}/chart" Target="{target}"/>'
            for rel_id, target in targets.items()
        )
        + "</Relationships>"
    )


def _workbook(
    *sheets: tuple[list[list[Any]], str | None],
    parts: dict[str, str] | None = None,
    hidden: tuple[int, ...] = (),
) -> bytes:
    """An XLSX file with the cells and the drawing part, if any, of each of `sheets`.

    `parts` are added to the package as they are.
    """
    book = openpyxl.Workbook()
    book.remove(book.active)
    for number, (rows, _) in enumerate(sheets, start=1):
        sheet = book.create_sheet(f"Sheet {number}")
        sheet.sheet_state = "hidden" if number in hidden else "visible"
        for row in rows:
            sheet.append(row)
    file = io.BytesIO()
    book.save(file)
    with ZipFile(file, "a", ZIP_DEFLATED) as archive:
        for number, (_, drawing) in enumerate(sheets, start=1):
            if drawing is None:
                continue
            target = f"../drawings/drawing{number}.xml"
            archive.writestr(
                f"xl/worksheets/_rels/sheet{number}.xml.rels",
                _rels(rId1=target).replace(f"{_REL_TYPE}/chart", f"{_REL_TYPE}/drawing"),
            )
            archive.writestr(f"xl/drawings/drawing{number}.xml", drawing)
        for name, content in (parts or {}).items():
            archive.writestr(name, content)
    content = file.getvalue()
    for number, (_, drawing) in enumerate(sheets, start=1):
        if drawing is not None:
            element = f'<drawing xmlns:r="{_REL_TYPE}" r:id="rId1"/></worksheet>'
            part = f"xl/worksheets/sheet{number}.xml"
            content = _replace_in_part(content, part, "</worksheet>", element)
    return content


def _partition(content: bytes, **kwargs: Any) -> list[Element]:
    return partition_xlsx(file=io.BytesIO(content), languages=["eng"], **kwargs)


def _texts(elements: list[Element]) -> list[str]:
    """The text of each element, with the cells of a table separated by a space."""
    return [" ".join(e.text.split()) if isinstance(e, Table) else e.text for e in elements]


_TABLE_TEXT = "Branch Orders Kingston 12 Dover 14"


# ================================================================================================
# WHAT IS READ
# ================================================================================================


@pytest.mark.parametrize("extension", ["xlsx", "xlsm"])
@pytest.mark.parametrize("source", ["file", "filename"])
def test_text_box_is_included_from_a_path_or_a_file(tmp_path: Path, source: str, extension: str):
    content = _workbook(
        (_TABLE, _drawing(_at(5, _shape("Refunds are not included in the totals."))))
    )
    if extension == "xlsm":
        content = _replace_in_part(
            content,
            "[Content_Types].xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
            "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
        )
    path = tmp_path / f"sales.{extension}"
    path.write_bytes(content)

    if source == "filename":
        elements = partition_xlsx(str(path), starting_page_number=3, languages=["eng"])
    else:
        elements = _partition(content, starting_page_number=3)

    assert [type(e) for e in elements] == [Table, Text]
    assert _texts(elements) == [_TABLE_TEXT, "Refunds are not included in the totals."]
    assert [e.metadata.page_name for e in elements] == ["Sheet 1", "Sheet 1"]
    assert [e.metadata.page_number for e in elements] == [3, 3]
    assert [e.metadata.filename for e in elements] == [
        path.name if source == "filename" else None
    ] * 2


def test_drawing_text_can_be_left_out():
    drawing = _drawing(_at(1, _shape("Note")), _at(5, _chart_frame()))
    parts = {
        "xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chart1.xml"),
        "xl/charts/chart1.xml": _chart("Orders"),
    }

    with_drawing = _partition(_workbook((_TABLE, drawing), parts=parts), include_drawing_text=False)
    without_drawing = _partition(_workbook((_TABLE, None)))

    assert [e.to_dict() for e in with_drawing] == [e.to_dict() for e in without_drawing]


def test_each_paragraph_is_an_element_and_a_line_break_is_a_newline():
    box = _shape(
        "Assumptions",
        "",
        "   ",
        _paragraph("Prices are in euros", "and do not include tax."),
        _paragraph("Dover opened in May", properties='<a:buChar char="•"/>'),
        _paragraph("Orders are counted once", properties='<a:buAutoNum type="arabicPeriod"/>'),
    )

    elements = _partition(_workbook(([], _drawing(_at(1, box), _at(2, _shape(""))))))

    assert [(type(e), e.text) for e in elements] == [
        (Text, "Assumptions"),
        (Text, "Prices are in euros\nand do not include tax."),
        (ListItem, "Dover opened in May"),
        (ListItem, "Orders are counted once"),
    ]


def test_text_split_into_runs_and_the_value_of_a_linked_cell_are_joined():
    paragraph = (
        "<a:p><a:r><a:t>Total </a:t></a:r><a:r><a:t>orders: </a:t></a:r>"
        '<a:fld id="{0}" type="TxLink"><a:rPr/><a:t>1,204</a:t></a:fld><a:endParaRPr/></a:p>'
    )

    assert _texts(_partition(_workbook(([], _drawing(_at(1, _shape(paragraph))))))) == [
        "Total orders: 1,204"
    ]


def test_shapes_in_nested_groups_are_read_in_order():
    group = _group(
        _shape("Receive"), _group(_shape("Check"), _group(_shape("Pack"))), _shape("Ship")
    )

    assert _texts(_partition(_workbook((_TABLE, _drawing(_at(6, group)))))) == [
        _TABLE_TEXT,
        "Receive",
        "Check",
        "Pack",
        "Ship",
    ]


def test_same_text_in_two_boxes_is_kept_twice():
    drawing = _drawing(_at(1, _shape("Draft")), _at(9, _shape("Draft")))

    assert _texts(_partition(_workbook((_TABLE, drawing)))) == [_TABLE_TEXT, "Draft", "Draft"]


@pytest.mark.parametrize("is_wrapper_around_anchor", [False, True])
@pytest.mark.parametrize("content", [_chart_frame(prefix="cx"), _shape("Regions")])
def test_the_box_that_replaces_an_unsupported_drawing_is_not_read(
    content: str, is_wrapper_around_anchor: bool
):
    """Excel stores one for a slicer and for a newer type of chart, such as a waterfall."""
    replacement = _shape("This chart is not available in your version of Excel.")
    drawing = (
        f"<mc:AlternateContent><mc:Choice>{_at(1, content)}</mc:Choice>"
        f"<mc:Fallback>{_at(1, replacement)}</mc:Fallback></mc:AlternateContent>"
        if is_wrapper_around_anchor
        else _at(
            1,
            f"<mc:AlternateContent><mc:Choice>{content}</mc:Choice>"
            f"<mc:Fallback>{replacement}</mc:Fallback></mc:AlternateContent>",
        )
    )
    parts = {
        "xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chartEx1.xml").replace(
            f"{_REL_TYPE}/chart", "http://schemas.microsoft.com/office/2014/relationships/chartEx"
        ),
        "xl/charts/chartEx1.xml": (
            f"<cx:chartSpace {_NAMESPACES}><cx:chart><cx:title><cx:tx><cx:txData>"
            "<cx:v>Regions</cx:v></cx:txData></cx:tx></cx:title></cx:chart></cx:chartSpace>"
        ),
    }

    elements = _partition(_workbook(([], _drawing(drawing)), parts=parts))

    assert _texts(elements) == ["Regions"]


def test_chart_titles_are_included_without_the_data_the_chart_takes_from_cells():
    book = openpyxl.Workbook()
    sheet = book.active
    for row in _TABLE:
        sheet.append(row)
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
    chart.title = "Orders by branch\nThis year"
    chart.x_axis.title = "District"
    chart.y_axis.title = "Thousands"
    sheet.add_chart(chart, "D1")
    file = io.BytesIO()
    book.save(file)

    elements = _partition(file.getvalue())

    assert [type(e) for e in elements] == [Table, Text, Text, Text]
    assert _texts(elements) == [
        _TABLE_TEXT,
        "Orders by branch\nThis year",
        "District",
        "Thousands",
    ]


def test_chart_title_linked_to_a_cell_is_read_from_the_chart():
    """It can show a cell on a worksheet that is not in the output."""
    linked = (
        "<c:tx><c:strRef><c:f>Lists!$A$1</c:f><c:strCache><c:ptCount val='1'/>"
        "<c:pt idx='0'><c:v>Orders in 2026</c:v></c:pt></c:strCache></c:strRef></c:tx>"
    )
    parts = {
        "xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="/xl/charts/chart1.xml"),
        "xl/charts/chart1.xml": _chart(linked),
    }

    elements = _partition(_workbook((_TABLE, _drawing(_at(1, _chart_frame()))), parts=parts))

    assert _texts(elements) == [_TABLE_TEXT, "Orders in 2026"]


def test_hidden_shapes_are_read_like_hidden_cells_and_hidden_sheets_follow_the_option():
    sheets = [
        (_TABLE, _drawing(_at(1, _shape("Hidden box", hidden=True)))),
        (_TABLE, _drawing(_at(1, _shape("Box on a hidden sheet")))),
        ([], _drawing(_at(1, _shape("Last sheet")))),
    ]
    content = _workbook(*sheets, hidden=(2,))

    elements = _partition(content)
    assert _texts(elements) == [
        _TABLE_TEXT,
        "Hidden box",
        _TABLE_TEXT,
        "Box on a hidden sheet",
        "Last sheet",
    ]
    assert [e.metadata.page_number for e in elements] == [1, 1, 2, 2, 3]

    elements = _partition(content, include_hidden_sheets=False)
    assert _texts(elements) == [_TABLE_TEXT, "Hidden box", "Last sheet"]
    assert [e.metadata.page_name for e in elements] == ["Sheet 1", "Sheet 1", "Sheet 3"]
    assert [e.metadata.page_number for e in elements] == [1, 1, 3]


# ================================================================================================
# WHERE IT IS PLACED
# ================================================================================================

_TWO_TABLES: list[list[Any]] = [
    [],
    [],
    [],
    [],
    *_TABLE,  # -- rows 5 to 7 --
    [],
    [],
    [],
    ["Costs by district"],  # -- row 11 --
    [],
    ["District", "Cost"],  # -- rows 13 to 14 --
    ["North", 3],
]


@pytest.mark.parametrize(
    ("row", "expected_index"),
    [
        (1, 0),  # -- above all cells --
        (4, 0),
        (5, 1),  # -- beside the first table --
        (7, 1),
        (10, 1),  # -- below it --
        (12, 2),  # -- below the heading in row 11 --
        (14, 3),  # -- beside the second table --
        (500, 3),  # -- below all cells --
    ],
)
def test_drawing_follows_the_cells_it_is_beside_or_below(row: int, expected_index: int):
    elements = _partition(_workbook((_TWO_TABLES, _drawing(_at(row, _shape("Note"))))))

    assert _texts(elements).index("Note") == expected_index


@pytest.mark.parametrize(("row", "expected_index"), [(1, 1), (3, 1), (6, 1), (8, 2), (10, 3)])
def test_header_row_is_part_of_the_first_table(row: int, expected_index: int):
    rows = _TWO_TABLES[4:]  # -- the tables are in rows 1 to 3 and 9 to 10 --

    elements = _partition(
        _workbook((rows, _drawing(_at(row, _shape("Note"))))), include_header=True
    )

    assert _texts(elements).index("Note") == expected_index


@pytest.mark.parametrize(("row", "expected_index"), [(1, 1), (2, 2), (3, 3)])
def test_heading_table_above_text_rows_comes_before_a_note_beside_it(row: int, expected_index: int):
    rows = [["Task", "Owner"], ["Check the stock"], ["Call the printer"]]

    elements = _partition(
        _workbook((rows, _drawing(_at(row, _shape("Note"))))), include_header=True
    )

    texts = _texts(elements)
    assert texts.pop(expected_index) == "Note"
    assert texts == ["Task Owner", "Check the stock", "Call the printer"]


def test_note_beside_a_single_cell_row_follows_that_row():
    rows = [["January"], ["February"], ["Branch", "Orders"], ["Dover", 14], ["March"], ["April"]]
    drawing = _drawing(*(_at(n, _shape(f"Note {n}")) for n in range(1, 7)))

    assert _texts(_partition(_workbook((rows, drawing)))) == [
        "January",
        "Note 1",
        "February",
        "Note 2",
        "Branch Orders Dover 14",
        "Note 3",
        "Note 4",
        "March",
        "Note 5",
        "April",
        "Note 6",
    ]


def test_drawings_are_ordered_by_position():
    drawing = _drawing(
        _at(9, _shape("Third")), _at(2, _shape("Second"), column=8), _at(2, _shape("First"))
    )

    assert _texts(_partition(_workbook((_TABLE, drawing)))) == [
        _TABLE_TEXT,
        "First",
        "Second",
        "Third",
    ]


@pytest.mark.parametrize(
    ("rows", "kwargs", "expected"),
    [
        # -- the table of a whole worksheet includes its empty rows, so nothing is above it --
        (_TWO_TABLES, {"find_subtable": False}, [Table, "Banner", "Note"]),
        ([], {}, ["Banner", "Note"]),
        ([], {"include_header": True}, ["Banner", "Note"]),
        ([["Branch", "Orders"]], {"include_header": True}, [Table, "Banner", "Note"]),
        ([[]] * 3 + [["Total"]], {}, ["Banner", "Total", "Note"]),
        ([[]] * 3 + _TABLE[:2], {"include_header": True}, ["Banner", Table, "Note"]),
        ([[]] + _TABLE[:2], {"include_header": True}, ["Banner", Table, "Note"]),
        (_TABLE, {"include_header": True}, [Table, "Banner", "Note"]),
        (
            [["Employee"], ["Alice"]],
            {"include_header": True},
            ["Employee", "Banner", "Alice", "Note"],
        ),
    ],
)
def test_drawings_are_kept_however_the_cells_are_read(
    rows: list[list[Any]], kwargs: dict[str, Any], expected: list[Any]
):
    drawing = _drawing(_at(1, _shape("Banner")), _at(6, _shape("Note")))

    elements = _partition(_workbook((rows, drawing)), **kwargs)

    assert [Table if isinstance(e, Table) else e.text for e in elements] == expected


def test_drawing_without_a_usable_anchor_is_placed_last():
    absolute = (
        f"<xdr:absoluteAnchor><xdr:pos x='0' y='0'/>{_shape('Absolute')}</xdr:absoluteAnchor>"
    )
    malformed = _at(1, _shape("Malformed")).replace("<xdr:row>0<", "<xdr:row>first<")
    drawing = _drawing(absolute, malformed, _at(1, _shape("Note")))

    assert _texts(_partition(_workbook((_TABLE, drawing)))) == [
        _TABLE_TEXT,
        "Note",
        "Absolute",
        "Malformed",
    ]


@pytest.mark.parametrize(("row", "expected_index"), [(1, 1), (3, 3), (4, 3), (6, 4), (7, 5)])
def test_note_between_two_blocks_of_text_rows_comes_before_the_later_one(
    row: int, expected_index: int
):
    """Only the first block adds a heading table, so the later one adds nothing above the note."""
    rows = [
        ["Task", "Owner", None, "Room", "Floor"],
        ["Check the stock"],
        ["Call the printer"],
        [],
        [],
        [None, None, None, "Meet in the kitchen"],
        [None, None, None, "Move to the office"],
    ]

    elements = _partition(
        _workbook((rows, _drawing(_at(row, _shape("Note"))))), include_header=True
    )

    texts = _texts(elements)
    assert texts.pop(expected_index) == "Note"
    assert texts == [
        "Task Owner",
        "Check the stock",
        "Call the printer",
        "Meet in the kitchen",
        "Move to the office",
    ]


def test_text_in_a_drawing_is_not_the_parent_of_the_cells_below_it():
    rows = [["Costs by district"], ["North", 3], ["South", 4], [], [], ["East", 5], ["West", 6]]
    content = _workbook((rows, _drawing(_at(2, _shape("Draft")), _at(3, _shape("Status")))))

    heading, *others = _partition(content)

    assert _texts(others) == ["North 3 South 4", "Draft", "Status", "East 5 West 6"]
    assert [e.metadata.parent_id for e in others] == [heading.id] * 4


def test_text_beside_a_table_is_chunked_right_after_that_table():
    drawing = _drawing(_at(6, _shape("Refunds are not included in the totals.")))

    chunks = chunk_by_title(_partition(_workbook((_TWO_TABLES, drawing))))

    assert _texts(chunks) == [
        _TABLE_TEXT,
        "Refunds are not included in the totals.\n\nCosts by district",
        "District Cost North 3",
    ]


# ================================================================================================
# BROKEN AND OVERSIZED DRAWINGS
# ================================================================================================


@pytest.mark.parametrize("drawing", ["<xdr:wsDr", "", None])
def test_broken_or_missing_drawing_is_skipped_with_a_warning(
    caplog: pytest.LogCaptureFixture, drawing: str | None
):
    good = _drawing(_at(1, _shape("Second note")))
    content = _workbook((_TABLE, drawing or ""), (_TABLE, good))
    if drawing is None:
        content = _replace_in_part(
            content, "xl/worksheets/_rels/sheet1.xml.rels", "drawing1.xml", "missing.xml"
        )

    elements = _partition(content)

    assert _texts(elements) == [_TABLE_TEXT, _TABLE_TEXT, "Second note"]
    assert caplog.text.count("Skipping 1 unreadable drawing(s) or chart(s)") == 1


@pytest.mark.parametrize(
    "parts",
    [
        {},  # -- no relationships --
        {"xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chart1.xml")},  # -- no part
        {
            "xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chart1.xml"),
            "xl/charts/chart1.xml": "<c:chartSpace",
        },
        {
            "xl/drawings/_rels/drawing1.xml.rels": "<Relationships",
            "xl/charts/chart1.xml": _chart("Orders"),
        },
    ],
)
def test_broken_chart_does_not_affect_the_shapes_around_it(
    caplog: pytest.LogCaptureFixture, parts: dict[str, str]
):
    drawing = _drawing(_at(1, _shape("Before")), _at(2, _chart_frame()), _at(3, _shape("After")))

    elements = _partition(_workbook((_TABLE, drawing), parts=parts))

    assert _texts(elements) == [_TABLE_TEXT, "Before", "After"]
    assert caplog.text.count("Skipping 1 unreadable drawing(s) or chart(s)") == 1


@pytest.mark.parametrize("target", ["../charts/chart1.xml", "/xl/charts/chart1.xml"])
def test_chart_is_found_beside_a_comment_and_a_relationship_without_a_target(
    caplog: pytest.LogCaptureFixture, target: str
):
    rels = _rels(rId1=target).replace(
        "<Relationship ", '<!-- --><Relationship Id="rId2"/><Relationship '
    )
    parts = {"xl/drawings/_rels/drawing1.xml.rels": rels, "xl/charts/chart1.xml": _chart("Orders")}
    drawing = _drawing(_at(1, _chart_frame()), _at(2, _chart_frame("rId2")))

    assert _texts(_partition(_workbook(([], drawing), parts=parts))) == ["Orders"]
    assert caplog.text.count("Skipping 1 unreadable drawing(s) or chart(s)") == 1


@pytest.mark.parametrize(
    ("rels", "expected_texts", "n_skipped"),
    [
        (_rels(rId1="../charts/chart1.xml"), ["Before", "Orders", "After"], 500),
        ("<Relationships", ["Before", "After"], 501),
    ],
    ids=["unknown ids", "broken relationships"],
)
def test_many_unreadable_charts_are_skipped_with_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rels: str,
    expected_texts: list[str],
    n_skipped: int,
):
    unknown = [_at(2, _chart_frame(f"rId{n}")) for n in range(2, 502)]
    drawing = _drawing(
        _at(1, _shape("Before")), *unknown, _at(3, _chart_frame()), _at(4, _shape("After"))
    )
    rels_path = "xl/drawings/_rels/drawing1.xml.rels"
    parts = {rels_path: rels, "xl/charts/chart1.xml": _chart("Orders")}
    paths = _record_paths_read(monkeypatch)

    elements = _partition(_workbook((_TABLE, drawing), parts=parts))

    assert _texts(elements) == [_TABLE_TEXT, *expected_texts]
    assert caplog.text.count("Skipping") == 1
    assert f"Skipping {n_skipped} unreadable drawing(s) or chart(s)" in caplog.text
    assert paths.count(rels_path) == 1


@pytest.mark.parametrize("find_subtable", [True, False])
@pytest.mark.parametrize("include_header", [True, False])
def test_cells_are_released_before_drawings_are_read(
    monkeypatch: pytest.MonkeyPatch, find_subtable: bool, include_header: bool
):
    """A large worksheet and a large drawing are not in memory at the same time."""
    frames: list[weakref.ref[Any]] = []
    released: list[bool] = []
    parse, read = xlsx.ExcelWorkbookReader.parse, xlsx._DrawingReader.read

    def parse_and_watch(self: Any, *args: Any, **kwargs: Any) -> Any:
        frame = parse(self, *args, **kwargs)
        frames.append(weakref.ref(frame))
        return frame

    def check_and_read(self: Any, sheet_name: str) -> Any:
        released.append(all(frame() is None for frame in frames))
        return read(self, sheet_name)

    monkeypatch.setattr(xlsx.ExcelWorkbookReader, "parse", parse_and_watch)
    monkeypatch.setattr(xlsx._DrawingReader, "read", check_and_read)
    sheet = (_TWO_TABLES, _drawing(_at(1, _shape("Note"))))

    elements = _partition(
        _workbook(sheet, sheet), find_subtable=find_subtable, include_header=include_header
    )

    assert _texts(elements).count("Note") == 2
    assert len(frames) == 2
    assert released == [True, True]


def test_position_is_read_once_for_an_anchor_with_many_shapes(monkeypatch: pytest.MonkeyPatch):
    drawing = _drawing(_at(1, "<xdr:sp/>" * 500 + _shape("Note") + "<xdr:sp/>" * 500))
    n_calls = 0
    anchor_position = xlsx._anchor_position

    def counted(anchor: Any) -> tuple[int, int]:
        nonlocal n_calls
        n_calls += 1
        return anchor_position(anchor)

    monkeypatch.setattr(xlsx, "_anchor_position", counted)

    assert _texts(_partition(_workbook(([], drawing)))) == ["Note"]
    assert n_calls == 1


def test_each_drawing_a_worksheet_refers_to_is_read_once(caplog: pytest.LogCaptureFixture):
    """The relationships can list one that was left behind before the one that Excel shows."""
    targets = {
        "rId2": "../drawings/missing&#10;CRITICAL.xml",
        "rId3": "../drawings/missing.xml",
        "rId4": "../drawings/drawing9.xml",
        "rId5": "../drawings/drawing9.xml",
        "rId1": "../drawings/drawing1.xml",
    }
    parts = {"xl/drawings/drawing9.xml": _drawing(_at(9, _shape("Left behind")))}
    content = _workbook((_TABLE, _drawing(_at(1, _shape("Shown")))), parts=parts)
    rels = _rels(**targets).replace(f"{_REL_TYPE}/chart", f"{_REL_TYPE}/drawing")
    path = "xl/worksheets/_rels/sheet1.xml.rels"
    with ZipFile(io.BytesIO(content)) as archive:
        content = _replace_in_part(content, path, archive.read(path).decode(), rels)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Shown", "Left behind"]
    assert caplog.text.count("Skipping 2 unreadable drawing(s) or chart(s)") == 1
    assert "missing\\nCRITICAL.xml" in caplog.text


def test_long_names_in_a_broken_file_are_cut_in_the_warning(caplog: pytest.LogCaptureFixture):
    long = "x" * 1_000_000
    drawing = _drawing(
        _at(1, _shape("Before")), _at(2, _chart_frame(long)), _at(3, _shape("After"))
    )
    parts = {"xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chart1.xml")}

    elements = _partition(_workbook((_TABLE, drawing), parts=parts))

    assert _texts(elements) == [_TABLE_TEXT, "Before", "After"]
    (record,) = [r for r in caplog.records if "Skipping" in r.getMessage()]
    assert "First in 'xl/drawings/drawing1.xml': KeyError('xxx" in record.getMessage()
    assert len(record.getMessage()) < 600


def test_relationships_of_a_worksheet_do_not_count_for_the_limits(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Each hyperlink on the worksheet is one of them."""
    drawing = _drawing(_at(1, _shape("Note")))
    links = "".join(
        f'<Relationship Id="rId{n}" Type="{_REL_TYPE}/hyperlink" Target="https://example.com/{n}"'
        ' TargetMode="External"/>'
        for n in range(2, 100)
    )
    content = _replace_in_part(
        _workbook((_TABLE, drawing)),
        "xl/worksheets/_rels/sheet1.xml.rels",
        "</Relationships>",
        links + "</Relationships>",
    )
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES_PER_WORKBOOK", len(drawing))

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"]
    assert "Skipping" not in caplog.text


def test_entities_in_a_drawing_are_not_expanded():
    drawing = '<!DOCTYPE wsDr [<!ENTITY e "expanded">]>' + _drawing(
        _at(1, _shape("A&e;")), _at(2, _shape("Note"))
    )

    elements = _partition(_workbook(([], drawing)))

    assert _texts(elements) == ["A", "Note"]


def test_xml_is_limited_for_a_part_and_for_the_whole_workbook(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    small, large = _drawing(_at(1, _shape("Small"))), _drawing(_at(1, _shape("L" * 200)))
    content = _workbook((_TABLE, large), (_TABLE, small), (_TABLE, small))

    monkeypatch.setattr(xlsx, "_MAX_DRAWING_PART_BYTES", len(small))
    assert _texts(_partition(content)) == [_TABLE_TEXT, *[_TABLE_TEXT, "Small"] * 2]

    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES_PER_WORKBOOK", 2 * len(small) - 1)
    assert _texts(_partition(content)) == [_TABLE_TEXT, _TABLE_TEXT, "Small", _TABLE_TEXT]
    assert caplog.text.count("it exceeds the size limit") == 3


@pytest.mark.parametrize(
    ("limit", "expected_texts", "read", "sheets_with_a_warning"),
    [
        (25, [_TABLE_TEXT, "A", "B", "C", _TABLE_TEXT, "D", "Orders", _TABLE_TEXT, "F"], "123", ""),
        (21, [_TABLE_TEXT, "A", "B", "C", _TABLE_TEXT, "D", "Orders", _TABLE_TEXT], "12", "3"),
        (20, [_TABLE_TEXT, "A", "B", "C", _TABLE_TEXT, "D", _TABLE_TEXT], "12", "23"),
        (10, [_TABLE_TEXT, "A", "B", "C", _TABLE_TEXT, _TABLE_TEXT], "1", "23"),
        (6, [_TABLE_TEXT, "A", "B", _TABLE_TEXT, _TABLE_TEXT], "1", "123"),
    ],
)
def test_objects_in_drawings_are_limited_for_the_whole_workbook(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    limit: int,
    expected_texts: list[str],
    read: str,
    sheets_with_a_warning: str,
):
    """The cells and the text before the limit are kept, and no drawing is read after it."""
    # -- 10 objects: 2 anchors, 2 shapes, and 3 paragraphs with a run --
    first = _drawing(_at(1, _shape("A", "B")), _at(2, _shape("C")))
    # -- 11 objects: 4 for "D", and an anchor, frame, relationship, chart, title, paragraph, run --
    second = _drawing(_at(1, _shape("D")), _at(2, _chart_frame()))
    third = _drawing(_at(1, _shape("F")))
    parts = {
        "xl/drawings/_rels/drawing2.xml.rels": _rels(rId1="../charts/chart1.xml"),
        "xl/charts/chart1.xml": _chart("Orders"),
    }
    content = _workbook((_TABLE, first), (_TABLE, second), (_TABLE, third), parts=parts)
    paths = _record_paths_read(monkeypatch)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_OBJECTS_PER_WORKBOOK", limit)

    assert _texts(_partition(content)) == expected_texts
    assert [path for path in paths if path.startswith("xl/drawings/drawing")] == [
        f"xl/drawings/drawing{number}.xml" for number in read
    ]
    warnings = [message for message in caplog.messages if message.startswith("Skipping")]
    assert len(warnings) == len(sheets_with_a_warning)
    for number, warning in zip(sheets_with_a_warning, warnings):
        assert f"Sheet {number}" in warning
        assert "the limit for objects in drawings is reached" in warning


def test_text_before_the_limit_is_kept_and_no_part_is_read_after_it(
    monkeypatch: pytest.MonkeyPatch,
):
    drawing = _drawing(_at(1, _shape("Note")), _at(2, _chart_frame()))
    parts = {
        "xl/drawings/_rels/drawing1.xml.rels": _rels(rId1="../charts/chart1.xml"),
        "xl/charts/chart1.xml": _chart("Orders", "Branch", "Amount"),
    }
    content = _workbook((_TABLE, drawing), parts=parts)
    paths = _record_paths_read(monkeypatch)

    # -- the limit is reached in the title of the second axis --
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_OBJECTS_PER_WORKBOOK", 16)
    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note", "Orders", "Branch"]

    # -- the last object is the frame of the chart --
    paths.clear()
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_OBJECTS_PER_WORKBOOK", 6)
    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"]
    assert paths == ["xl/drawings/drawing1.xml"]


@pytest.mark.parametrize(
    "without_text",
    [
        _at(2, "") * 50,
        _at(2, "<xdr:sp/>" * 50),
        _at(2, _group() * 50),
        _at(2, "<mc:AlternateContent/>" * 50),
        _at(2, _shape(*["<a:p></a:p>"] * 50)),
        _at(2, _shape("<a:p>" + "<a:r/>" * 50 + "</a:p>")),
        _at(2, _chart_frame("unknown") * 50),
        _at(2, _chart_frame("rId1")),
        _at(2, _chart_frame("rId2")),
        _at(2, _chart_frame("rId3")),
    ],
    ids=[
        "anchors",
        "shapes",
        "groups",
        "alternate contents",
        "paragraphs",
        "runs",
        "broken charts",
        "axes",
        "chart titles",
        "charts",
    ],
)
def test_objects_without_text_count_for_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, without_text: str
):
    drawing = _drawing(_at(1, _shape("Before")), without_text, _at(3, _shape("After")))
    parts = {
        "xl/drawings/_rels/drawing1.xml.rels": _rels(
            **{f"rId{n}": f"../charts/chart{n}.xml" for n in (1, 2, 3)}
        ),
        "xl/charts/chart1.xml": _chart().replace(
            "<c:plotArea>", "<c:plotArea>" + "<c:valAx/>" * 50
        ),
        "xl/charts/chart3.xml": _chart().replace("<c:chart>", "<c:chart/>" * 50 + "<c:chart>"),
        "xl/charts/chart2.xml": _chart().replace("<c:chart>", "<c:chart>" + "<c:title/>" * 50),
    }
    second = _drawing(_at(1, _shape("Next sheet")))
    content = _workbook((_TABLE, drawing), (_TABLE, second), parts=parts)
    assert _texts(_partition(content)) == [
        *[_TABLE_TEXT, "Before", "After"],
        *[_TABLE_TEXT, "Next sheet"],
    ]
    caplog.clear()
    paths = _record_paths_read(monkeypatch)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_OBJECTS_PER_WORKBOOK", 50)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Before", _TABLE_TEXT]
    assert "xl/drawings/drawing2.xml" not in paths
    warnings = [message for message in caplog.messages if message.startswith("Skipping")]
    assert len(warnings) == 2
    assert "the limit for objects in drawings is reached" in warnings[1]


@pytest.mark.parametrize(
    ("chart", "titles", "n_warnings"), [("<broken", [], 1), (_chart("Orders"), ["Orders"], 0)]
)
def test_chart_shown_by_many_frames_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    chart: str,
    titles: list[str],
    n_warnings: int,
):
    n_frames = 500
    frames = [
        shape for n in range(n_frames) for shape in (_at(n, _shape(f"{n}")), _at(n, _chart_frame()))
    ]
    drawing = _drawing(*frames)
    rels = _rels(rId1="../charts/chart1.xml")
    parts = {"xl/drawings/_rels/drawing1.xml.rels": rels, "xl/charts/chart1.xml": chart}
    content = _workbook(([], drawing), parts=parts)
    paths = _record_paths_read(monkeypatch)

    assert _texts(_partition(content)) == [
        text for n in range(n_frames) for text in (f"{n}", *titles)
    ]
    assert paths == [
        "xl/drawings/drawing1.xml",
        "xl/drawings/_rels/drawing1.xml.rels",
        "xl/charts/chart1.xml",
    ]
    assert caplog.text.count("Skipping 500 unreadable drawing(s) or chart(s)") == n_warnings

    # -- each frame still counts for the size limit, because it repeats the titles --
    budget = len(drawing) + len(rels) + 3 * len(chart)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES_PER_WORKBOOK", budget)
    assert _texts(_partition(content)).count("Orders") == 3 * len(titles)


def _record_paths_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A list that gets the path of each drawing and chart that is read from now on."""
    paths: list[str] = []
    read_xml = xlsx._DrawingReader._read_xml

    def record_and_read(self: Any, path: str) -> Any:
        if self._objects_left:
            paths.append(path)
        return read_xml(self, path)

    monkeypatch.setattr(xlsx._DrawingReader, "_read_xml", record_and_read)
    return paths


def _replace_in_part(content: bytes, part: str, old: str, new: str) -> bytes:
    file = io.BytesIO()
    with ZipFile(io.BytesIO(content)) as source, ZipFile(file, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            data = source.read(name)
            if name == part:
                assert old.encode() in data
                data = data.replace(old.encode(), new.encode())
            target.writestr(name, data)
    return file.getvalue()
