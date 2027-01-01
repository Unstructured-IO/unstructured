from __future__ import annotations

import gc
import io
import os
import subprocess
import sys
import weakref
import zlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZIP_STORED, ZipFile

import openpyxl
import pytest
from lxml import etree

from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Element, ListItem, Table, Text
from unstructured.partition import xlsx
from unstructured.partition.xlsx import partition_xlsx

_NAMESPACES = (
    'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"'
    ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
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


def _at(row: int, content: str, column: int = 4) -> str:
    """Anchor `content` with its top-left corner in the cell at 1-based `row` and `column`."""
    return (
        f"<xdr:twoCellAnchor><xdr:from><xdr:col>{column - 1}</xdr:col><xdr:colOff>0</xdr:colOff>"
        f"<xdr:row>{row - 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>{content}"
        "<xdr:clientData/></xdr:twoCellAnchor>"
    )


def _drawing(*anchors: str) -> str:
    return f"<xdr:wsDr {_NAMESPACES}>{''.join(anchors)}</xdr:wsDr>"


def _rels(**targets: str) -> str:
    """A relationships part with a drawing relationship for each id."""
    return (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="{rel_id}" Type="{_REL_TYPE}/drawing" Target="{target}"/>'
            for rel_id, target in targets.items()
        )
        + "</Relationships>"
    )


def _workbook(
    *sheets: tuple[list[list[Any]], str | bytes | None],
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
                _rels(rId1=target),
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
    drawing = _drawing(_at(1, _shape("Note")))

    with_drawing = _partition(_workbook((_TABLE, drawing)), include_drawing_text=False)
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
        _paragraph(
            "Returns are left out", properties='<a:buBlip><a:blip r:embed="rId1"/></a:buBlip>'
        ),
    )

    elements = _partition(_workbook(([], _drawing(_at(1, box), _at(2, _shape(""))))))

    assert [(type(e), e.text) for e in elements] == [
        (Text, "Assumptions"),
        (Text, "Prices are in euros\nand do not include tax."),
        (ListItem, "Dover opened in May"),
        (ListItem, "Orders are counted once"),
        (ListItem, "Returns are left out"),
    ]


def test_text_split_into_runs_and_the_value_of_a_linked_cell_are_joined():
    paragraph = (
        "<a:p><a:r><a:t>To<!-- -->tal </a:t></a:r><a:r><a:t>orders: </a:t></a:r>"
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
@pytest.mark.parametrize(
    ("content", "expected_texts"),
    [("<xdr:graphicFrame/>", ["Note"]), (_shape("Regions"), ["Regions", "Note"])],
)
def test_the_box_that_replaces_an_unsupported_drawing_is_not_read(
    content: str, expected_texts: list[str], is_wrapper_around_anchor: bool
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

    elements = _partition(_workbook(([], _drawing(drawing, _at(2, _shape("Note"))))))

    assert _texts(elements) == expected_texts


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


@pytest.mark.parametrize("row", [1, 2, 3])
def test_text_row_below_the_headings_belongs_to_the_first_table(row: int):
    rows = [["Region", "Sales"], ["2025"], ["North", 5], ["South", 6]]
    content = _workbook((rows, _drawing(_at(row, _shape("Note")))))

    assert _texts(_partition(content, include_header=True)) == [
        *["2025", "Region Sales North 5 South 6", "Note"]
    ]


def test_note_above_a_table_that_does_not_show_the_header_row_comes_first():
    rows = [["Report"], [], [], [], [], [None, "Branch", "Orders"], [None, "Dover", 14]]
    content = _workbook((rows, _drawing(_at(2, _shape("Note")))))

    texts = _texts(_partition(content, include_header=True))

    assert texts.index("Note") == len(texts) - 2
    assert texts[-1].endswith("Branch Orders Dover 14")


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
        (_TABLE[:1] + [[]] * 6 + _TABLE[1:], {"include_header": True}, [Table, "Banner", "Note"]),
        (
            [[]] * 2 + [["Employee"], ["Alice"]],
            {"include_header": True},
            ["Banner", "Employee", "Alice", "Note"],
        ),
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
    assert caplog.text.count("Skipped 1 unreadable drawing(s).") == 1


def test_drawing_with_an_impossible_place_in_the_file_is_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    getinfo = ZipFile.getinfo

    def misplaced(self: ZipFile, name: str) -> Any:
        info = getinfo(self, name)
        if name == "xl/drawings/drawing1.xml":
            info.header_offset = 2**63
        return info

    note = _drawing(_at(1, _shape("Note")))
    content = _workbook((_TABLE, note), (_TABLE, note))
    monkeypatch.setattr(ZipFile, "getinfo", misplaced)

    assert _texts(_partition(content)) == [_TABLE_TEXT, _TABLE_TEXT, "Note"]
    assert "Skipped 1 unreadable drawing(s)." in caplog.text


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
    rels = _rels(**targets)
    path = "xl/worksheets/_rels/sheet1.xml.rels"
    with ZipFile(io.BytesIO(content)) as archive:
        content = _replace_in_part(content, path, archive.read(path).decode(), rels)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Shown", "Left behind"]
    assert caplog.text.count("Skipped 2 unreadable drawing(s).") == 1
    assert "missing\\nCRITICAL.xml" in caplog.text


def test_broken_drawings_give_one_short_warning_for_the_whole_workbook(
    caplog: pytest.LogCaptureFixture,
):
    name = "x" * 10_000
    broken = f"<xdr:wsDr {_NAMESPACES}><{name}></xdr:wsDr>"

    elements = _partition(
        _workbook(*[(_TABLE, broken)] * 20, (_TABLE, _drawing(_at(1, _shape("Note")))))
    )

    assert _texts(elements) == [*[_TABLE_TEXT] * 21, "Note"]
    (warning,) = [message for message in caplog.messages if "drawing" in message]
    assert "Skipped 20 unreadable drawing(s). First '../drawings/drawing1.xml'" in warning
    assert "on worksheet 'Sheet 1': ExpatError(" in warning
    assert len(warning) < 600


@pytest.mark.parametrize(
    "error", [ElementTree.ParseError("bad"), etree.XMLSyntaxError("bad", 1, 1, 1)]
)
def test_unreadable_relationships_keep_the_cells_and_the_other_drawings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
):
    fromstring = xlsx.fromstring
    results = iter([fromstring, error, fromstring])

    def parse(data: bytes) -> Any:
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result(data)

    monkeypatch.setattr(xlsx, "fromstring", parse)
    content = _workbook(*[(_TABLE, _drawing(_at(1, _shape(f"Note {n}")))) for n in (1, 2, 3)])

    assert _texts(_partition(content)) == [
        *[_TABLE_TEXT, "Note 1", _TABLE_TEXT, _TABLE_TEXT, "Note 3"]
    ]
    assert caplog.text.count("Skipped 1 unreadable drawing(s).") == 1
    assert "'relationships' on worksheet 'Sheet 2'" in caplog.text


def test_relationships_are_read_with_the_parser_of_openpyxl(tmp_path: Path):
    """Without lxml it accepts a text that is too long for the default limit of lxml."""
    content = _workbook((_TABLE, _drawing(_at(1, _shape("Note")))))
    rels = "xl/worksheets/_rels/sheet1.xml.rels"
    content = _replace_in_part(
        content, rels, "</Relationships>", "x" * 10_000_001 + "</Relationships>"
    )
    (tmp_path / "book.xlsx").write_bytes(content)
    code = (
        "import sys; from unstructured.partition.xlsx import partition_xlsx;"
        "elements = partition_xlsx(sys.argv[1], languages=['eng']);"
        "print([' '.join(e.text.split()) for e in elements])"
    )

    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "book.xlsx")],
        env={**os.environ, "OPENPYXL_LXML": "False"},
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == str([_TABLE_TEXT, "Note"]), result.stderr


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
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 1_000 + len(drawing))

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"]
    assert "drawing" not in caplog.text


def test_drawing_outside_the_workbook_is_left_alone(caplog: pytest.LogCaptureFixture):
    """As openpyxl does. It is not unreadable, so there is nothing to warn about."""
    link = (
        f'<Relationship Id="rId9" Type="{_REL_TYPE}/drawing" Target="a.xml" TargetMode="External"/>'
    )
    content = _replace_in_part(
        _workbook((_TABLE, _drawing(_at(1, _shape("Note"))))),
        "xl/worksheets/_rels/sheet1.xml.rels",
        "</Relationships>",
        link + "</Relationships>",
    )

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"]
    assert "drawing" not in caplog.text


def test_only_elements_refer_to_a_drawing():
    """The attributes of a processing instruction are just its text, but lxml looks for them."""
    instruction = f'<?x Type="{_REL_TYPE}/drawing" Target="../drawings/drawing9.xml"?>'
    content = _replace_in_part(
        _workbook(
            (_TABLE, _drawing(_at(1, _shape("Note")))),
            parts={"xl/drawings/drawing9.xml": _drawing(_at(1, _shape("Not shown")))},
        ),
        "xl/worksheets/_rels/sheet1.xml.rels",
        "</Relationships>",
        instruction + "</Relationships>",
    )

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"]


def test_long_names_of_drawings_count_for_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    note = _drawing(_at(1, _shape("Note")))
    content = _replace_in_part(
        _workbook((_TABLE, note), (_TABLE, note)),
        "xl/worksheets/_rels/sheet1.xml.rels",
        "</Relationships>",
        f'<Relationship Id="rId9" Type="{_REL_TYPE}/drawing" Target="{"x" * 50_000}"/>'
        "</Relationships>",
    )
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 50_000)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note", _TABLE_TEXT]
    assert "cut off from worksheet 'Sheet 2' on" in caplog.text


def test_drawing_that_defines_entities_is_not_read(caplog: pytest.LogCaptureFixture):
    """Office doesn't write them, and leaving them out can change what a sentence says."""
    entity = '<!DOCTYPE wsDr [<!ENTITY e "not">]>' + _drawing(_at(1, _shape("Do &e; pay")))
    note = _drawing(_at(1, _shape("Note")))

    assert _texts(_partition(_workbook(([], entity), ([], note)))) == ["Note"]
    assert "Skipped 1 unreadable drawing(s)." in caplog.text


@pytest.mark.parametrize(
    ("name", "n_drawings", "expected_notes", "cut_off_at"),
    [
        ("_MAX_DRAWING_PARAGRAPHS", 3, ["A", "B", "C"], None),
        ("_MAX_DRAWING_PARAGRAPHS", 2, ["A", "B"], "Sheet 3"),
        ("_MAX_DRAWING_PARAGRAPHS", 0, [], "Sheet 1"),
        ("_MAX_DRAWING_BYTES", 3, ["A", "B", "C"], None),
        ("_MAX_DRAWING_BYTES", 2, ["A", "B"], "Sheet 3"),
        ("_MAX_DRAWING_BYTES", 0, [], "Sheet 1"),
    ],
)
def test_limits_are_for_all_drawings_of_the_workbook_together(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    n_drawings: int,
    expected_notes: list[str],
    cut_off_at: str | None,
):
    """The cells and the text before the limit stay, and one warning says where the text ends."""
    sheets = [(_TABLE, _drawing(_at(1, _shape(note)))) for note in "ABC"]
    content = _workbook(*sheets, *[(_TABLE, sheets[0][1])] * 20 * bool(cut_off_at))
    with ZipFile(io.BytesIO(content)) as archive:
        sizes = [archive.getinfo(f"xl/drawings/drawing{n}.xml") for n in (1, 2, 3)]
    costs = [1_000 + size.file_size for size in sizes]
    limit = sum(costs[:n_drawings]) if name == "_MAX_DRAWING_BYTES" else n_drawings
    monkeypatch.setattr(xlsx, name, limit)

    elements = _partition(content)

    texts = _texts(elements)
    assert [text for text in texts if text != _TABLE_TEXT] == expected_notes
    assert texts.count(_TABLE_TEXT) == (23 if cut_off_at else 3)
    warnings = [message for message in caplog.messages if "drawing" in message]
    assert len(warnings) == bool(cut_off_at)
    if cut_off_at:
        assert f"Their text is cut off from worksheet '{cut_off_at}' on." in warnings[0]


@pytest.mark.parametrize(
    "without_text",
    [
        _at(2, "") * 5_000,
        _at(2, "<xdr:sp/>" * 5_000),
        _at(2, _group() * 5_000),
        _at(2, "<xdr:graphicFrame/>" * 5_000),
        _at(2, "<mc:AlternateContent/>" * 5_000),
        _at(2, _shape(*["<a:p></a:p>"] * 5_000)),
        _at(2, _shape("<a:p>" + "<a:r/>" * 5_000 + "</a:p>")),
        _at(2, "<xdr:unknown/>" * 5_000),
        _at(2, '<xdr:sp a="" b="" c="" d=""/>' * 1_000),
    ],
    ids=[
        *["anchors", "shapes", "groups", "frames", "alternate contents", "paragraphs", "runs"],
        *["unknown elements", "attributes"],
    ],
)
def test_reading_stops_at_the_limit_when_there_is_no_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, without_text: str
):
    drawing = _drawing(_at(1, _shape("Before")), without_text, _at(3, _shape("After")))
    content = _workbook((_TABLE, drawing), (_TABLE, _drawing(_at(1, _shape("Next sheet")))))
    assert _texts(_partition(content)) == [
        *[_TABLE_TEXT, "Before", "After"],
        *[_TABLE_TEXT, "Next sheet"],
    ]
    assert "drawing" not in caplog.text
    monkeypatch.setattr(xlsx, "_DRAWING_CHUNK_BYTES", 1_000)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 8_000)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Before", _TABLE_TEXT]
    assert caplog.text.count("Their text is cut off from worksheet 'Sheet 1' on.") == 1


@pytest.mark.parametrize("kind", ["empty", "missing", "tiny", "damaged", "other compression"])
def test_drawings_that_give_nothing_count_for_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
):
    """Any number of worksheets can refer to them."""
    part = "xl/drawings/other.xml"
    note = _drawing(_at(1, _shape("Note")))
    content = _workbook(
        *[(_TABLE, note)] * 30,
        parts={} if kind == "missing" else {part: {"empty": "", "tiny": "<a/>"}.get(kind, note)},
    )
    for number in range(1, 30):
        rels = f"xl/worksheets/_rels/sheet{number}.xml.rels"
        content = _replace_in_part(content, rels, f"drawing{number}.xml", "other.xml")
    if kind == "other compression":
        content = _replace_in_part(content, part, "", "", {part: ZIP_BZIP2})
    if kind == "damaged":
        content = _replace_in_part(content, part, "", "", {part: ZIP_STORED})
        content = content.replace(b"Note", b"Nope", 1)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 20_000)

    assert _texts(_partition(content)) == [_TABLE_TEXT] * 30
    assert caplog.text.count("Their text is cut off from worksheet") == 1


def test_no_part_of_a_paragraph_is_returned_when_the_text_is_cut_off(
    monkeypatch: pytest.MonkeyPatch,
):
    runs = "<a:r><a:t>Share this only</a:t></a:r><a:r><a:t> with approval.</a:t></a:r>"
    drawing = _drawing(_at(1, _shape(f"<a:p>{runs}</a:p>", "Second", "Third")))
    content = _workbook(([], drawing))
    paragraphs = ["Share this only with approval.", "Second", "Third"]
    n_paragraphs = set()

    for size in range(0, len(drawing) + 10, 10):
        monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 1_000 + size)
        texts = _texts(_partition(content))
        assert texts == paragraphs[: len(texts)]
        n_paragraphs.add(len(texts))

    assert n_paragraphs == {0, 1, 2, 3}


@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED])
def test_limit_does_not_depend_on_the_compression(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, compression: int
):
    drawing = _drawing(_at(1, _shape(*[f"Note {n}" for n in range(500)])))
    content = _workbook(([], drawing), ([], drawing))
    parts = {f"xl/drawings/drawing{n}.xml": compression for n in (1, 2)}
    content = _replace_in_part(content, "", "", "", parts)
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 2 * (1_000 + len(drawing)))

    assert len(_partition(content)) == 1_000
    assert "drawing" not in caplog.text


def test_compressed_data_that_gives_no_xml_counts_for_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    class CompressorWithEmptyBlocks:
        def __init__(self, *_: Any):
            self._compressor = zlib.compressobj(wbits=-15)

        def compress(self, data: bytes) -> bytes:
            return b"\0\0\0\xff\xff" * 5_000 + self._compressor.compress(data)

        def flush(self) -> bytes:
            return self._compressor.flush()

    content = _workbook(*[(_TABLE, _drawing(_at(1, _shape("Note"))))] * 3)
    with monkeypatch.context() as patch:
        patch.setattr("zipfile._get_compressor", CompressorWithEmptyBlocks)
        content = _replace_in_part(content, "", "", "")
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_BYTES", 40_000)

    assert _texts(_partition(content)) == [_TABLE_TEXT, "Note"] * 2 + [_TABLE_TEXT]
    assert "Their text is cut off from worksheet 'Sheet 2' on." in caplog.text


@pytest.mark.parametrize("encoding", ["UTF-8", "utf-8", "UTF-16", "windows-1252", "x" * 1_000])
def test_only_the_encodings_of_office_are_read(encoding: str):
    is_read = encoding.upper() in ("UTF-8", "UTF-16")
    drawing = f'<?xml version="1.0" encoding="{encoding}"?>' + _drawing(_at(1, _shape("Größe")))
    data = drawing.encode(encoding if is_read else "ascii", "replace")

    assert _texts(_partition(_workbook(([], data)))) == ["Größe"] * is_read


@pytest.mark.parametrize(
    "error", [TimeoutError, MemoryError, type("JobTimeLimit", (Exception,), {})]
)
def test_an_error_that_is_not_about_the_drawing_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
):
    def stop(self: Any, tag: str, _: Any) -> None:
        raise error()

    monkeypatch.setattr(xlsx._DrawingText, "_on_start", stop)

    with pytest.raises(error):
        _partition(_workbook((_TABLE, _drawing(_at(1, _shape("Note"))))))


def test_broken_drawing_does_not_use_up_the_paragraphs_of_the_others(
    monkeypatch: pytest.MonkeyPatch,
):
    broken = _drawing(_at(1, _shape(*["Lost"] * 100)))[:-5]
    monkeypatch.setattr(xlsx, "_MAX_DRAWING_PARAGRAPHS", 100)

    elements = _partition(_workbook(([], broken), ([], _drawing(_at(1, _shape("Note"))))))

    assert _texts(elements) == ["Note"]


def test_parser_is_released_before_the_next_worksheet_is_read(monkeypatch: pytest.MonkeyPatch):
    texts: list[weakref.ref[Any]] = []
    released: list[bool] = []
    new_parser, parse = xlsx._DrawingText.new_parser, xlsx.ExcelWorkbookReader.parse

    def new_and_watch(self: Any) -> Any:
        texts.append(weakref.ref(self))
        return new_parser(self)

    def check_and_parse(self: Any, *args: Any, **kwargs: Any) -> Any:
        released.append(all(text() is None for text in texts))
        return parse(self, *args, **kwargs)

    monkeypatch.setattr(xlsx._DrawingText, "new_parser", new_and_watch)
    monkeypatch.setattr(xlsx.ExcelWorkbookReader, "parse", check_and_parse)
    note = _drawing(_at(1, _shape("Note")))
    gc.disable()
    try:
        elements = _partition(_workbook(([], note), ([], note[:-5]), ([], note)))
    finally:
        gc.enable()

    assert _texts(elements) == ["Note", "Note"]
    assert len(texts) == 3
    assert released == [True, True, True]


def test_drawing_with_very_deep_groups_is_not_read(caplog: pytest.LogCaptureFixture):
    deep = _drawing(_at(1, "<xdr:grpSp>" * 300 + _shape("Deep") + "</xdr:grpSp>" * 300))

    assert _texts(_partition(_workbook(([], deep), ([], _drawing(_at(1, _shape("Note"))))))) == [
        "Note"
    ]
    assert "Skipped 1 unreadable drawing(s)." in caplog.text


def _replace_in_part(
    content: bytes, part: str, old: str, new: str, compression: dict[str, int] | None = None
) -> bytes:
    file = io.BytesIO()
    with ZipFile(io.BytesIO(content)) as source, ZipFile(file, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            data = source.read(name)
            if name == part:
                assert old.encode() in data
                data = data.replace(old.encode(), new.encode())
            target.writestr(name, data, (compression or {}).get(name))
    return file.getvalue()
