import gc
import io
import weakref
from zipfile import ZipFile

import openpyxl
import pytest

from unstructured.partition import xlsx


@pytest.mark.parametrize("find_subtable", [False, True])
@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("infer_table_structure", [False, True])
def test_partition_preserves_values_and_releases_worksheet_frames_before_reading_next(
    monkeypatch, find_subtable, include_header, infer_table_structure
):
    """Keep mixed cell values intact while releasing each completed worksheet frame."""
    workbook = openpyxl.Workbook()
    for number in range(3):
        sheet = workbook.active if number == 0 else workbook.create_sheet()
        sheet.title = f"Page {number}"
        sheet.append(["Product", "Quantity", "Active", "Reading", "Code", "Integer", "Scientific"])
        sheet.append([f"Item {number}", number + 1, True, 1e-7, "007", 12345, 1e23])
        sheet.append([f"Other {number}", None, False, -2.75e-29, "001"])
        sheet.append([f"Last {number}", number + 2, None, 1.23456789012345, "NA"])
    original, file = io.BytesIO(), io.BytesIO()
    workbook.save(original)
    with ZipFile(original) as source, ZipFile(file, "w") as target:
        for entry in source.infolist():
            data = source.read(entry)
            if entry.filename.startswith("xl/worksheets/sheet") and entry.filename.endswith(".xml"):
                # The exact integer and scientific value have the same nearest double.
                assert data.count(b"<v>12345</v>") == 1
                data = data.replace(b"<v>12345</v>", b"<v>99999999999999991611392</v>")
            target.writestr(entry, data)
    original_parse = xlsx.ExcelWorkbookReader.parse
    previous = None
    parsed = []

    def parse(reader, name, *, header=None):
        nonlocal previous
        gc.collect()
        assert previous is None or previous() is None, "previous worksheet is still resident"
        frame = original_parse(reader, name, header=header)
        previous = weakref.ref(frame)
        parsed.append(name)
        return frame

    monkeypatch.setattr(xlsx.ExcelWorkbookReader, "parse", parse)

    elements = xlsx.partition_xlsx(
        file=file,
        find_subtable=find_subtable,
        include_header=include_header,
        infer_table_structure=infer_table_structure,
        starting_page_number=7,
        languages=["eng"],
    )

    assert parsed == ["Page 0", "Page 1", "Page 2"]
    assert [e.metadata.page_number for e in elements] == [7, 8, 9]
    assert [e.metadata.page_name for e in elements] == parsed
    for number, element in enumerate(elements):
        rows = [
            ("Product", "Quantity", "Active", "Reading", "Code", "Integer", "Scientific"),
            (
                f"Item {number}",
                str(number + 1),
                "True",
                "1e-07",
                "007",
                "99999999999999991611392",
                "1e+23",
            ),
            (f"Other {number}", "", "False", "-2.75e-29", "001", "", ""),
            (f"Last {number}", str(number + 2), "", "1.23456789012345", "NA", "", ""),
        ]
        assert element.text == "\n\n".join(" ".join(cell for cell in row if cell) for row in rows)
        if infer_table_structure:
            html_rows = [
                "<tr>" + "".join(f"<td>{cell}</td>" if cell else "<td/>" for cell in row) + "</tr>"
                for row in rows
            ]
            assert element.metadata.text_as_html == "<table>" + "".join(html_rows) + "</table>"
        else:
            assert element.metadata.text_as_html is None
    gc.collect()
    assert previous() is None
