import io
from zipfile import ZipFile

import openpyxl
import pandas as pd
import pytest

from unstructured.partition.xlsx import _iter_worksheet_shapes, open_excel_workbook, partition_xlsx


@pytest.mark.parametrize("find_subtable", [False, True])
@pytest.mark.parametrize(
    "error", ["#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A"]
)
def test_excel_error_cells_remain_visible_in_text_and_html(find_subtable, error):
    book = openpyxl.Workbook()
    book.active.append(["Check", "Result"])
    book.active.append(["Calculation", error])
    assert book.active["B2"].data_type == "e"
    file = io.BytesIO()
    book.save(file)

    elements = partition_xlsx(
        file=file, find_subtable=find_subtable, include_cell_errors=True, languages=["eng"]
    )

    assert len(elements) == 1
    assert error in elements[0].text
    assert f"<td>{error}</td>" in elements[0].metadata.text_as_html


def test_error_only_sheet_is_not_discarded_as_empty():
    book = openpyxl.Workbook()
    book.active["A1"] = "#REF!"
    file = io.BytesIO()
    book.save(file)

    assert [
        element.text
        for element in partition_xlsx(file=file, include_cell_errors=True, languages=["eng"])
    ] == ["#REF!"]


@pytest.mark.parametrize("compact", [False, True])
def test_reader_preserves_error_text_without_changing_blank_numeric_or_boolean_cells(compact):
    book = openpyxl.Workbook()
    book.active.append(["#DIV/0!", None, 3.5, True, "NA"])
    file = io.BytesIO()
    book.save(file)

    with open_excel_workbook(
        file.getvalue(), compact_empty_rows=compact, preserve_error_cells=True
    ) as reader:
        frame = reader.parse("Sheet")

    assert frame.iloc[0, 0] == "#DIV/0!"
    assert pd.isna(frame.iloc[0, 1])
    assert frame.iloc[0, 2] == 3.5
    assert bool(frame.iloc[0, 3]) is True
    assert frame.iloc[0, 4] == "NA"


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("preserve_error_cells", [False, True])
def test_error_preservation_keeps_display_conversion_and_empty_cells(compact, preserve_error_cells):
    book = openpyxl.Workbook()
    book.active.append(["#REF!", 1e23, True, 3.5, None, "NA"])
    file = io.BytesIO()
    book.save(file)

    with open_excel_workbook(
        file.getvalue(),
        compact_empty_rows=compact,
        for_display=True,
        preserve_error_cells=preserve_error_cells,
    ) as reader:
        frame = reader.parse("Sheet")

    if preserve_error_cells:
        assert frame.iloc[0, 0] == "#REF!"
    else:
        assert pd.isna(frame.iloc[0, 0])
    assert frame.iloc[0, 1:4].tolist() == ["1e+23", "True", "3.5"]
    assert pd.isna(frame.iloc[0, 4])
    assert frame.iloc[0, 5] == "NA"


@pytest.mark.parametrize("compact", [False, True])
def test_valueless_error_does_not_extend_the_measured_sheet(compact):
    book = openpyxl.Workbook()
    book.active["A1"] = "data"
    source = io.BytesIO()
    book.save(source)
    result = io.BytesIO()
    with ZipFile(source) as original, ZipFile(result, "w") as output:
        for name in original.namelist():
            data = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = data.replace(
                    b"</sheetData>", b'<row r="500"><c r="ZZ500" t="e"/></row></sheetData>'
                )
            output.writestr(name, data)
    payload = result.getvalue()
    measured = list(_iter_worksheet_shapes(payload, "openpyxl", compact))[-1][2:]
    with open_excel_workbook(
        payload, compact_empty_rows=compact, preserve_error_cells=True
    ) as reader:
        assert reader.parse("Sheet").shape == measured == (1, 1)
