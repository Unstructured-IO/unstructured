# pyright: reportPrivateUsage=false

"""Test-suite for the `unstructured.partition.xlsx` module."""

from __future__ import annotations

import base64
import io
import logging
import re
import sys
import tempfile
import zipfile
import zlib
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable
from zipfile import ZipFile

import networkx as nx
import numpy as np
import openpyxl
import pandas as pd
import pandas.testing as pdt
import pytest
from pandas.io.excel._openpyxl import OpenpyxlReader
from pytest_mock import MockerFixture

import unstructured.partition.xlsx as xlsx_module
from test_unstructured.partition.test_constants import (
    EXPECTED_TABLE_XLSX,
    EXPECTED_TEXT_XLSX,
    EXPECTED_TITLE,
)
from test_unstructured.unit_utils import (
    FixtureRequest,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
)
from unstructured.cleaners.core import clean_extra_whitespace
from unstructured.documents.elements import ListItem, Table, Text, Title
from unstructured.errors import UnprocessableEntityError
from unstructured.partition.xlsx import (
    _SPREADSHEET_NAMESPACES,
    _ConnectedComponent,
    _ConnectedComponents,
    _iter_part_elements,
    _iter_worksheet_shapes,
    _RowCompactingOpenpyxlReader,
    _SubtableParser,
    _XlsxPartitionerOptions,
    partition_xlsx,
)

EXPECTED_FILETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

EXCEPTED_PAGE_NAME = "Stanley Cups"


# ------------------------------------------------------------------------------------------------
# INTEGRATION TESTS
# ------------------------------------------------------------------------------------------------
# These test `partition_xlsx()` as a whole by calling `partition_xlsx()` and inspecting the
# outputs.
# ------------------------------------------------------------------------------------------------


_MIXED_CELL_ROWS = (
    ("Item", "Count", "Active", "Reading", "Mixed", "Number", "Mixed reading", "Date", "Error"),
    ("pen", 12, True, 1e-7, 1, 1e23, "text", datetime(2024, 2, 3, 12, 34, 56), 9007199254740991),
    ("ink", None, False, -2.75e-29, True, -1e23, None, None, "#N/A"),
    ("pad", 9007199254740991, None, 0, 0, 6.02214076e23, 1e23),
    ("007", 0, True, 1.23456789012345, False, 2**53, -1e23),
    ("tape", -3, False, None, "001", 2**53 + 2, 6.02214076e23),
    ("card", None, None, None, None, 1e300, 2**53),
    ("clip", None, None, None, None, 1, 2**53 + 2),
    ("box", None, None, None, None, -1, 1e300),
    (-1e23,),
)


@pytest.fixture(params=["xlsx", "xls"])
def mixed_cell_workbook(request: FixtureRequest) -> bytes:
    if request.param == "xls":
        # Generate with xlwt, which is only needed when updating this BIFF fixture:
        # book = xlwt.Workbook()
        # sheet = book.add_sheet("Stock")
        # for r, row in enumerate(_MIXED_CELL_ROWS):
        #     for c, v in enumerate(row):
        #         if v == "#N/A": sheet.row(r).set_cell_error(c, 0x2A)
        #         elif isinstance(v, datetime):
        #             sheet.write(r, c, v, xlwt.easyxf(num_format_str="YYYY-MM-DD hh:mm:ss"))
        #         elif v is not None: sheet.write(r, c, v)
        # book.save(stream); encode stream.getvalue() with zlib and base64.
        return zlib.decompress(
            base64.b64decode(
                "eJztWF1oFFcUPvfO767ZZDeNbbUgq6CtqQFtHyyi2cSsf4Wkah+sItRNdqhLzG4YNyX6YK02UGgLhT419UXQB1/8ebC2VUHB/i"
                "AFS/sgCGK2lr70qX/SB832nHPvjBO7ggttijBnmTP3nHPv+b45d+7c2fnuWmbq6Jn5NXhAusGA6XoC7IhP4JEIjDRgvF6nZnB2"
                "8ajH8lhJwsWJtC04n/rWoTmk+a6BhNPmZdQAP+KxE0ZhoFL2srMoa5lDQRCHNagFHEFPK8xjVu2sh1g/wfoU97zAuoc9H7Beg3"
                "2nxA64lhvofEnfxa/JRRxrBcp7jsfcYM8KmAvf0F381odC9bWg1y8V9jxmgQVmCxwDnNANXtnzyX4ajmOlYDtKV39/Vz6f3b17"
                "1cjIqr17p6ADZ/0Y/FnPAvwRLO9L2dg/u34B6P9rpt95iN/F2XzQ/5E0AQ5CfRevlglIwXsmRSx4tVoZGr4Lk3QD8IH+TVVvxA"
                "Loq4yVq7jme4eqpTc9vGG2eoViqfwGhvpL414RQwNjI4Oen9KOrK86YIp8oephv3W+X/ENgFGvjM6qN15Fo1QeJlehiHr58pUU"
                "KIx6bKxAY6jgF+m0pzSKvsHKeBJZqUdResajKMVLtAV1Edq4neGFmsYS3D3x6/f9g5tzr7PnIG8/apNaTKWAOrxNI3BwK0eSrG"
                "kD6+QRz7M+xFmf4fZ81h1YMjwv2TxXN9Yf5j7vcHQJ4rzI8kPu2Uj7OWxP/LLlswUTt3NLsX1yQ21/x8nruaOwCDGLOJ5+h2GZ"
                "WCYmPyb5PBechX6g3WQ97x8PN1emNfe6mm3RBvf09WRYK4uqI0JL6lopy0DLCC0TLTO0LLSs0LLRskPLQcsJLRctVzMSDRgJZk"
                "Q1PiCTfMUZeIEQpIttyfwMnA/BfDaeujD52/X93aqvqXFVnDjdebn2tew6m1eZiVcyjDtYs+M7zn91euHPPcpD3NSmlusjfrIB"
                "P8n85mhGkhmpjJIZ9X7S/srCsvhCRc2Qr4zyuaKihNcpCMngOs1EMhipRWc3uBIBu4vI3WA8xUfyjKh+hPPUl9uuTtRu5ZXHjl"
                "SC0MwGaCbnSem6m+E6IaZmpO4mo97c/v7aq5d+z6moGdbAZHQlPX3KE0G/QuhWA3SL0Vs1usXod/BKKb+la6z6EVabRrMYTUTQ"
                "LEYLrp7Q7AZoNqOldRabsxwZg3dX/7TygPLYkaugLE6DLA5nyWjODmcJ7j6HM4hIBrdBBpcztOsMLmegV2HK4HKGgBVlSPD6vJ"
                "+BeiU4Q1DdbtkOn0rGhPuShFhiiSWWWGL514U2Odpz6HWFXiJoK1ebrvqucw+P6f/n00QssyBboYK/Kv6XXAdlPPuwr6n750mw"
                "RJBLPOKY4HshyTZE92EYBpnHcFPYJPjHSUSv55EHppuGepg0jT/dDM//GP9vgFtgpA=="
            )
        )

    workbook = openpyxl.Workbook()
    for row in _MIXED_CELL_ROWS:
        workbook.active.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


@pytest.mark.parametrize("find_subtable", [True, False])
@pytest.mark.parametrize("include_header", [True, False])
@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_xlsx_reads_each_cell_as_written(
    mixed_cell_workbook: bytes,
    find_subtable: bool,
    include_header: bool,
    infer_table_structure: bool,
):
    table, *trailing = partition_xlsx(
        file=io.BytesIO(mixed_cell_workbook),
        find_subtable=find_subtable,
        include_header=include_header,
        infer_table_structure=infer_table_structure,
    )

    assert isinstance(table, Table)
    rows = [
        ("Item", "Count", "Active", "Reading", "Mixed", "Number", "Mixed reading", "Date", "Error"),
        (
            "pen",
            "12",
            "True",
            "1e-07",
            "1",
            "1e+23",
            "text",
            "2024-02-03 12:34:56",
            "9007199254740991",
        ),
        ("ink", "", "False", "-2.75e-29", "True", "-1e+23", "", "", ""),
        ("pad", "9007199254740991", "", "0", "0", "6.02214076e+23", "1e+23", "", ""),
        ("007", "0", "True", "1.23456789012345", "False", "9007199254740992", "-1e+23", "", ""),
        ("tape", "-3", "False", "", "001", "9007199254740994", "6.02214076e+23", "", ""),
        ("card", "", "", "", "", "1e+300", "9007199254740992", "", ""),
        ("clip", "", "", "", "", "1", "9007199254740994", "", ""),
        ("box", "", "", "", "", "-1", "1e+300", "", ""),
    ]
    if find_subtable:
        assert [element.text for element in trailing] == ["-1e+23"]
    else:
        assert not trailing
        rows.append(("-1e+23", "", "", "", "", "", "", "", ""))

    assert table.text == "\n\n".join(" ".join(cell for cell in row if cell) for row in rows)
    if infer_table_structure:
        html_rows = [
            "<tr>" + "".join(f"<td>{cell}</td>" if cell else "<td/>" for cell in row) + "</tr>"
            for row in rows
        ]
        assert table.metadata.text_as_html == "<table>" + "".join(html_rows) + "</table>"
    else:
        assert table.metadata.text_as_html is None


_REPEATED_LABEL_ROWS = (
    ("Code", "Amount", None, "Amount", "Amount.1", 1.5, 2, 1.5),
    ("A-1", "12.30", "x", "14.10", "00001", "a", "b", "c"),
)


@pytest.fixture(params=["xlsx", "xls"])
def repeated_label_workbook(request: FixtureRequest) -> bytes:
    if request.param == "xls":
        # -- generated from `_REPEATED_LABEL_ROWS` the way `mixed_cell_workbook` describes --
        return zlib.decompress(
            base64.b64decode(
                "eNrtWE1oE0EU/mbzs0lM0qSmYiuUULBqrSGxHry02yjak6XVg0UFzd9BUhMJEdSL1ZqjIHhSvBR68VL1"
                "4g8q6M2DUNGDIAiJHj0JFjy0Wd+87C6J9tCAFi37LfPmvTfz5r3dmTezu28Xw9W5hz01/IIROFDXvXA3"
                "6QQVrymEQO26Llmz9lDRbfxX8HpoIt0uPAu8UeUcyvmuQcED5yuiwGcqp3Ae48VCLrqOOMAxpISMYZio"
                "wF3SBNHNUXUyzTDdzPQ+93zOdJQ1N5gOU9+qOIFFbXxgv7GKp5Q+bgtCjvuYbT6yJoEuvJar+MpN0ejr"
                "QrJ0NjX9bzb0Ov2YB83bWK6QK6Wmq4jQBM5jSY8C381MfRm19eurFyD9j1a9uor+luIEZqCf4QVeQQBL"
                "DtniwrFyMZNfxiT8JG6iQh0PFrM5Ss/kueKFQtljMrEEmST3JFy0evfGhuK0Qi5Kfl8sEac6TkiQLkUl"
                "TSXjk5s4J32oJekDnAx+oll0MB/mlAjRtr5879u7I+kJ7TRrZnijbxwH2+UdQMdVaUHGQW5RYB4HA8zv"
                "ZnqNR93GfA/TCN0p1f0TXQZzeJb7XOfWfhphiPFe29HE7yS+8nXySW/li7aL+IWx2uXIwgdtDn10PGXJ"
                "Xl6zGBSD4s5tiaeaWQtj6/jEtPu3bcSjhIzYdePM68AKfMyGmTYk+XSEJTlaJKfx5F5gK89lGCcVae3j"
                "MSSvsh+xih/BfRzGWIL9OC1JIcllSdKr25KkV9WSpFePJblJ8lqSasQyonTiEU/VaNMh74MNGzZs2LBh"
                "w4aNDQxhvK47Gt8Y/HopXypV47/OCpW6/Ztkw+IoinSV6cP0EApUl3CprfWzBS5hjiXWaGP+L5Q4Tt5L"
                "yCPNceTbXr/0OSea72fNhqE/l0Lt+q+3E+df9v8THrTTWw=="
            )
        )

    workbook = openpyxl.Workbook()
    for row in _REPEATED_LABEL_ROWS:
        workbook.active.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


@pytest.mark.parametrize("find_subtable", [True, False])
def test_partition_xlsx_keeps_a_repeated_header_label_as_written(
    repeated_label_workbook: bytes, find_subtable: bool
):
    (table,) = partition_xlsx(
        file=io.BytesIO(repeated_label_workbook), find_subtable=find_subtable, include_header=True
    )

    assert table.text == (
        "Code Amount Unnamed: 2 Amount Amount.1 1.5 2 1.5\n\nA-1 12.30 x 14.10 00001 a b c"
    )
    assert table.metadata.text_as_html == (
        "<table><tr><td>Code</td><td>Amount</td><td>Unnamed: 2</td><td>Amount</td>"
        "<td>Amount.1</td><td>1.5</td><td>2</td><td>1.5</td></tr>"
        "<tr><td>A-1</td><td>12.30</td><td>x</td><td>14.10</td>"
        "<td>00001</td><td>a</td><td>b</td><td>c</td></tr></table>"
    )


def test_partition_xlsx_keeps_a_repeated_header_label_when_a_later_row_is_wider_than_the_header():
    book = openpyxl.Workbook()
    for row in [["Amount", "Amount"], [1, 2], [3, 4, 5]]:
        book.active.append(row)
    stream = io.BytesIO()
    book.save(stream)

    (table,) = partition_xlsx(file=stream, include_header=True)

    assert table.text == "Amount Amount Unnamed: 2\n\n1 2\n\n3 4 5"


@pytest.mark.parametrize("find_subtable", [True, False])
def test_partition_xlsx_leaves_a_missing_date_empty_under_a_header(find_subtable: bool):
    book = openpyxl.Workbook()
    book.active.append(["Invoice", "Paid on", "Amount"])
    book.active.append(["INV-1", datetime(2024, 1, 5), 1200])
    book.active.append(["INV-2", None, 980])
    stream = io.BytesIO()
    book.save(stream)

    (table,) = partition_xlsx(file=stream, find_subtable=find_subtable, include_header=True)

    assert table.text == "Invoice Paid on Amount\n\nINV-1 2024-01-05 1200\n\nINV-2 980"
    assert table.metadata.text_as_html == (
        "<table><tr><td>Invoice</td><td>Paid on</td><td>Amount</td></tr>"
        "<tr><td>INV-1</td><td>2024-01-05</td><td>1200</td></tr>"
        "<tr><td>INV-2</td><td/><td>980</td></tr></table>"
    )


@pytest.mark.parametrize("find_subtable", [False, True])
def test_xlsx_keeps_exact_integer_tokens_distinct_from_scientific_numbers(find_subtable: bool):
    # Both cells have the same nearest double. Only the first stores the full integer in XML.
    book = openpyxl.Workbook()
    book.active.append(["Integer", "Reading"])
    book.active.append([12345, 1e23])
    original, modified = io.BytesIO(), io.BytesIO()
    book.save(original)
    with ZipFile(original) as source, ZipFile(modified, "w") as target:
        for entry in source.infolist():
            data = source.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                assert data.count(b"<v>12345</v>") == 1
                data = data.replace(b"<v>12345</v>", b"<v>99999999999999991611392</v>")
            target.writestr(entry, data)
    (table,) = partition_xlsx(file=modified, find_subtable=find_subtable, include_header=True)
    assert table.text == "Integer Reading\n\n99999999999999991611392 1e+23"
    assert table.metadata.text_as_html == (
        "<table><tr><td>Integer</td><td>Reading</td></tr>"
        "<tr><td>99999999999999991611392</td><td>1e+23</td></tr></table>"
    )


def test_partition_xlsx_from_filename():
    elements = partition_xlsx("example-docs/stanley-cups.xlsx", include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert len(elements) == 4

    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[1].metadata.text_as_html == EXPECTED_TABLE_XLSX
    assert elements[1].metadata.page_number == 1
    assert elements[1].metadata.filetype == EXPECTED_FILETYPE
    assert elements[1].metadata.page_name == EXCEPTED_PAGE_NAME
    assert elements[1].metadata.filename == "stanley-cups.xlsx"


def test_partition_xlsx_from_SpooledTemporaryFile_with_emoji():
    with tempfile.SpooledTemporaryFile() as f:
        with open("example-docs/emoji.xlsx", "rb") as g:
            f.write(g.read())

        elements = partition_xlsx(file=f, include_header=False)

    assert sum(isinstance(element, Text) for element in elements) == 1
    assert len(elements) == 1
    assert clean_extra_whitespace(elements[0].text) == "🤠😅"


def test_partition_xlsx_raises_on_no_file_or_path_provided():
    with pytest.raises(ValueError, match="Either 'filename' or 'file' argument must be specif"):
        partition_xlsx()


def test_partition_xlsx_from_filename_with_metadata_filename():
    elements = partition_xlsx(
        "example-docs/stanley-cups.xlsx", metadata_filename="test", include_header=False
    )

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert sum(isinstance(element, Title) for element in elements) == 2
    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[0].metadata.filename == "test"


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_xlsx_infer_table_structure(infer_table_structure: bool):
    elements = partition_xlsx(
        "example-docs/stanley-cups.xlsx", infer_table_structure=infer_table_structure
    )
    table_elements = [e for e in elements if isinstance(e, Table)]
    for table_element in table_elements:
        table_element_has_text_as_html_field = (
            hasattr(table_element.metadata, "text_as_html")
            and table_element.metadata.text_as_html is not None
        )
        assert table_element_has_text_as_html_field == infer_table_structure


def test_partition_xlsx_from_filename_with_header():
    elements = partition_xlsx("example-docs/stanley-cups.xlsx", include_header=True)

    assert len(elements) == 2
    assert all(isinstance(e, Table) for e in elements)
    e = elements[0]
    assert e.text == "Stanley Cups Unnamed: 1 Unnamed: 2\n\n" + EXPECTED_TEXT_XLSX
    assert e.metadata.text_as_html is not None


def test_partition_xlsx_from_file():
    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        elements = partition_xlsx(file=f, include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert len(elements) == 4
    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[1].metadata.text_as_html == EXPECTED_TABLE_XLSX
    assert elements[1].metadata.page_number == 1
    assert elements[1].metadata.filetype == EXPECTED_FILETYPE
    assert elements[1].metadata.page_name == EXCEPTED_PAGE_NAME
    assert elements[1].metadata.filename is None


def test_partition_xlsx_reads_a_stream_that_cannot_seek():
    # -- a pipe reports seekable() as false and raises UnsupportedOperation on seek --
    class Pipe(io.RawIOBase):
        def __init__(self, data: bytes):
            self._data = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def seekable(self) -> bool:
            return False

        def readinto(self, buffer: Any) -> int:
            chunk = self._data.read(len(buffer))
            buffer[: len(chunk)] = chunk
            return len(chunk)

    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        payload = f.read()

    elements = partition_xlsx(file=io.BufferedReader(Pipe(payload)), include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert len(elements) == 4
    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[1].metadata.text_as_html == EXPECTED_TABLE_XLSX


def test_partition_xlsx_rewinds_a_seekable_file_before_reading():
    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        stream = io.BytesIO(f.read())
    stream.seek(8)

    elements = partition_xlsx(file=stream, include_header=False)

    assert len(elements) == 4
    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].metadata.text_as_html == EXPECTED_TABLE_XLSX


def test_partition_xlsx_from_file_like_object_with_name():
    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        file = io.BytesIO(f.read())
    file.name = "stanley-cups-downloaded-from-network.xlsx"

    elements = partition_xlsx(file=file, include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert len(elements) == 4
    assert clean_extra_whitespace(elements[0].text) == EXPECTED_TITLE
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[1].metadata.text_as_html == EXPECTED_TABLE_XLSX
    assert elements[1].metadata.page_number == 1
    assert elements[1].metadata.filetype == EXPECTED_FILETYPE
    assert elements[1].metadata.page_name == EXCEPTED_PAGE_NAME


def test_partition_xlsx_from_file_with_metadata_filename():
    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        elements = partition_xlsx(file=f, metadata_filename="test", include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert elements[1].text == EXPECTED_TEXT_XLSX
    assert elements[1].metadata.filename == "test"


def test_partition_xlsx_from_file_with_header():
    with open("example-docs/stanley-cups.xlsx", "rb") as f:
        elements = partition_xlsx(file=f, include_header=True)

    assert len(elements) == 2
    assert all(isinstance(e, Table) for e in elements)
    e = elements[0]
    assert e.text == "Stanley Cups Unnamed: 1 Unnamed: 2\n\n" + EXPECTED_TEXT_XLSX
    assert e.metadata.text_as_html is not None


def test_partition_xlsx_password_protected_raises_exception():
    with pytest.raises(UnprocessableEntityError):
        partition_xlsx(filename="example-docs/password_protected.xlsx")


@pytest.mark.parametrize(
    ("element", "replacement"),
    [
        # -- openpyxl raises TypeError for the first two, then IndexError and ValueError --
        ("fills", "<fills><fill/><fill/></fills>"),
        ("cellStyles", '<cellStyles><cellStyle xfId="0"/></cellStyles>'),
        ("fonts", "<fonts/>"),
        ("borders", '<borders><border><left style="unknown"/></border></borders>'),
    ],
)
@pytest.mark.parametrize("find_subtable", [True, False])
def test_partition_xlsx_reads_a_workbook_with_cell_styles_openpyxl_rejects(
    tmp_path: Path, find_subtable: bool, element: str, replacement: str
):
    file_path = _write_xlsx(
        tmp_path,
        {
            "Orders": {
                (1, 1): "Order",
                (1, 2): "Date",
                (1, 3): "Units",
                (2, 1): "A1",
                (2, 2): datetime(2026, 3, 1),
                (2, 3): 46082,
            }
        },
    )
    expected = partition_xlsx(file_path, find_subtable=find_subtable)
    # -- a date and a number are told apart only by the number format --
    assert expected[0].text == "Order Date Units\n\nA1 2026-03-01 00:00:00 46082"
    file = _replace_in_styles(file_path, element, replacement)
    with pytest.raises((IndexError, TypeError, ValueError)):
        openpyxl.load_workbook(file)

    elements = partition_xlsx(file=file, find_subtable=find_subtable)

    assert [e.text for e in elements] == [e.text for e in expected]
    assert [e.metadata.text_as_html for e in elements] == [
        e.metadata.text_as_html for e in expected
    ]


def test_partition_xlsx_keeps_a_custom_date_format_when_openpyxl_rejects_the_cell_styles(
    tmp_path: Path,
):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    assert worksheet is not None
    for row in (["Order", "Date", "Price"], ["A1", 46082, 46082]):
        worksheet.append(row)
    worksheet["B2"].number_format = 'dd "de" mmmm'
    worksheet["C2"].number_format = '#,##0.00 "EUR"'
    file_path = str(tmp_path / "workbook.xlsx")
    workbook.save(file_path)

    elements = partition_xlsx(file=_replace_in_styles(file_path, "fills", "<fills><fill/></fills>"))

    text = elements[0].text
    assert text.startswith("Order Date Price\n\nA1 2026-03-01")
    assert text.endswith(" 46082")


def test_partition_xlsx_reads_dates_when_a_cell_style_has_alternate_versions(tmp_path: Path):
    """Hancom Office wraps some cell styles in `mc:AlternateContent`."""
    file_path = _write_xlsx(
        tmp_path,
        {
            "Orders": {
                (1, 1): "Order",
                (1, 2): "Date",
                (1, 3): "Units",
                (2, 1): "A1",
                (2, 2): datetime(2026, 3, 1),
                (2, 3): 46082,
            }
        },
    )
    file = _replace_in_styles(
        file_path,
        "cellXfs",
        "<cellXfs>"
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="hs"><xf numFmtId="0"/></mc:Choice>'
        '<mc:Fallback><xf numFmtId="0"/></mc:Fallback>'
        "</mc:AlternateContent>"
        '<xf numFmtId="22"/>'
        "</cellXfs>"
        "<fills><fill/></fills>",
    )

    elements = partition_xlsx(file=file)

    assert elements[0].text == "Order Date Units\n\nA1 2026-03-01 00:00:00 46082"


def test_partition_xlsx_still_raises_when_the_cell_styles_are_not_the_problem(tmp_path: Path):
    file_path = _write_xlsx(tmp_path, {"Sheet": {(1, 1): "a", (1, 2): "b"}})
    file = _replace_in_part(file_path, "xl/worksheets/sheet1.xml", 'r="B1"', 'r="B"')

    with pytest.raises(ValueError, match="invalid literal"):
        partition_xlsx(file=file)


def test_partition_xlsx_reads_xls_whose_workbook_stream_ends_in_padding():
    # -- written by `xlwt`; msoffcrypto's encryption check raises `struct.error` on the few bytes
    # -- of padding at the end of its Workbook stream (nolze/msoffcrypto-tool#83) --
    elements = partition_xlsx(example_doc_path("xlwt-padded-workbook.xls"))

    assert [(type(e).__name__, e.text) for e in elements] == [
        ("Table", "Fruit Count\n\nApple 3\n\nPear 7")
    ]
    assert elements[0].metadata.page_name == "Fruit"


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_xlsx_from_file_path_gets_last_modified_from_filesystem(mocker: MockerFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    mocker.patch(
        "unstructured.partition.xlsx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_xlsx(example_doc_path("stanley-cups.xlsx"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_xlsx_from_file_gets_last_modified_None():
    with open(example_doc_path("stanley-cups.xlsx"), "rb") as f:
        elements = partition_xlsx(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_xlsx_from_file_path_prefers_metadata_last_modified(mocker: MockerFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.xlsx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_xlsx(
        example_doc_path("stanley-cups.xlsx"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_xlsx_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    with open(example_doc_path("stanley-cups.xlsx"), "rb") as f:
        elements = partition_xlsx(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_partition_xlsx_with_json():
    elements = partition_xlsx(example_doc_path("stanley-cups.xlsx"), include_header=False)
    assert_round_trips_through_JSON(elements)


def test_partition_xlsx_metadata_language_from_filename():
    elements = partition_xlsx("example-docs/stanley-cups.xlsx", include_header=False)

    assert sum(isinstance(element, Table) for element in elements) == 2
    assert len(elements) == 4
    assert elements[0].metadata.languages == ["eng"]


def test_partition_xlsx_subtables():
    assert partition_xlsx("example-docs/xlsx-subtable-cases.xlsx") == [
        Table("a b\n\nc d e"),
        ListItem("f"),
        Title("a"),
        Table("b c\n\nd e"),
        Title("a"),
        Title("b"),
        Table("c d\n\ne f"),
        Table("a b\n\nc d"),
        ListItem("2. e"),
        Table("a b\n\nc d"),
        Title("e"),
        Title("f"),
        Title("a"),
        Table("b c\n\nd e"),
        Title("f"),
        Title("a"),
        Title("b"),
        Table("c d\n\ne f"),
        Title("g"),
        Title("a"),
        Table("b c\n\nd e"),
        Title("f"),
        Title("g"),
        Title("a"),
        Title("b"),
        Table("c d\n\ne f"),
        Title("g"),
        Title("h"),
        Table("a b c"),
        Title("a"),
        Table("b c d"),
        Table("a b c"),
        Title("d"),
        Title("e"),
    ]


def test_partition_xlsx_element_metadata_has_languages():
    elements = partition_xlsx("example-docs/stanley-cups.xlsx")
    assert elements[0].metadata.languages == ["eng"]


def test_partition_eml_respects_detect_language_per_element():
    elements = partition_xlsx(
        "example-docs/language-docs/eng_spa.xlsx", detect_language_per_element=True
    )

    langs = {e.metadata.languages[0] for e in elements if e.metadata.languages}
    assert "eng" in langs
    assert "spa" in langs


def test_partition_xlsx_with_more_than_1k_cells():
    old_recursion_limit = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(1000)
        partition_xlsx("example-docs/more-than-1k-cells.xlsx")
    finally:
        sys.setrecursionlimit(old_recursion_limit)


def test_partition_xlsx_generated_dense_table_preserves_text_and_html(tmp_path: Path):
    xlsx_path = _write_generated_xlsx(
        tmp_path,
        [
            ["Team", "Location", "Stanley Cups"],
            ["Blues", "STL", 1],
            ["Flyers", "PHI", 2],
        ],
    )

    elements = partition_xlsx(str(xlsx_path))

    assert elements == [Table("Team Location Stanley Cups\n\nBlues STL 1\n\nFlyers PHI 2")]
    assert elements[0].metadata.text_as_html == (
        "<table>"
        "<tr><td>Team</td><td>Location</td><td>Stanley Cups</td></tr>"
        "<tr><td>Blues</td><td>STL</td><td>1</td></tr>"
        "<tr><td>Flyers</td><td>PHI</td><td>2</td></tr>"
        "</table>"
    )
    assert elements[0].metadata.page_name == "Sheet1"
    assert elements[0].metadata.page_number == 1


def test_partition_xlsx_generated_sparse_far_edge_cells_preserves_text_and_html(tmp_path: Path):
    rows = [[None for _ in range(10)] for _ in range(8)]
    rows[0][0] = "Far Edge Title"
    rows[6][8] = "Key"
    rows[6][9] = "Value"
    rows[7][8] = "answer"
    rows[7][9] = 42
    xlsx_path = _write_generated_xlsx(tmp_path, rows)

    elements = partition_xlsx(str(xlsx_path))

    assert elements == [Title("Far Edge Title"), Table("Key Value\n\nanswer 42")]
    assert elements[1].metadata.text_as_html == (
        "<table><tr><td>Key</td><td>Value</td></tr><tr><td>answer</td><td>42</td></tr></table>"
    )


def test_partition_xlsx_generated_separated_blocks_and_single_cell_rows(tmp_path: Path):
    xlsx_path = _write_generated_xlsx(
        tmp_path,
        [
            ["North Report", None, None, None, None, None],
            ["Region", "Revenue", None, None, None, None],
            ["North", 100, None, None, None, None],
            [None, "Reviewed", None, None, None, None],
            [None, None, None, None, None, None],
            [None, None, None, "South Report", None, None],
            [None, None, None, "Region", "Revenue", None],
            [None, None, None, "EU", 200, None],
            [None, None, None, None, "Approved", None],
            [None, None, None, None, None, None],
            ["A", "B", None, None, "C", "D"],
            [1, 2, None, None, 3, 4],
        ],
    )

    elements = partition_xlsx(str(xlsx_path))

    assert elements == [
        Title("North Report"),
        Table("Region Revenue\n\nNorth 100"),
        Title("Reviewed"),
        Title("South Report"),
        Table("Region Revenue\n\nEU 200"),
        Title("Approved"),
        Table("A B C D\n\n1 2 3 4"),
    ]
    assert elements[1].metadata.text_as_html == (
        "<table><tr><td>Region</td><td>Revenue</td></tr><tr><td>North</td><td>100</td></tr></table>"
    )
    assert elements[4].metadata.text_as_html == (
        "<table><tr><td>Region</td><td>Revenue</td></tr><tr><td>EU</td><td>200</td></tr></table>"
    )
    assert elements[6].metadata.text_as_html == (
        "<table>"
        "<tr><td>A</td><td>B</td><td/><td/><td>C</td><td>D</td></tr>"
        "<tr><td>1</td><td>2</td><td/><td/><td>3</td><td>4</td></tr>"
        "</table>"
    )


# -- worksheet cell-count limit ------------------------------------------------------------------


def test_partition_xlsx_rejects_a_stray_far_cell_before_pandas_reads_it(
    tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("XLSX_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- one cell in the last column makes each of 400 rows 16,384 cells wide: 6.5M cells --
    cells = {(row, 1): f"r{row}" for row in range(1, 401)}
    file_path = _write_xlsx(tmp_path, {"Sheet": {**cells, (400, 16_384): "c"}})
    read_excel_ = mocker.patch.object(pd, "read_excel")
    reader_ = mocker.patch("unstructured.partition.xlsx._RowCompactingOpenpyxlReader")

    with pytest.raises(UnprocessableEntityError, match="rows x 16,384 columns"):
        partition_xlsx(file_path)

    read_excel_.assert_not_called()
    reader_.assert_not_called()


def test_partition_xlsx_partitions_a_stray_cell_in_the_last_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("XLSX_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- the empty rows before a far-away row are read as one, so this spans 4 x 5 cells --
    file_path = _write_xlsx(tmp_path, {"Sheet": {(1, 1): "a", (2, 3): "b", (1_048_576, 5): "c"}})

    elements = partition_xlsx(file_path)

    assert [e.text for e in elements] == ["a", "b", "c"]


def test_partition_xlsx_rejects_a_stray_cell_in_the_last_row_of_a_whole_worksheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("XLSX_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- a whole worksheet is rendered with all its empty rows, so this spans 1M x 5 cells --
    file_path = _write_xlsx(tmp_path, {"Sheet": {(1, 1): "a", (2, 3): "b", (1_048_576, 5): "c"}})

    with pytest.raises(UnprocessableEntityError, match="1,048,576 rows x 5 columns"):
        partition_xlsx(file_path, find_subtable=False)


def test_partition_xlsx_partitions_a_stray_far_cell_within_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("XLSX_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    file_path = _write_xlsx(tmp_path, {"Sheet": {(1, 1): "a", (1, 2): "b", (200_000, 3): "c"}})

    elements = partition_xlsx(file_path)

    assert [e.text for e in elements] == ["a b", "c"]


def test_partition_xlsx_limits_cells_summed_across_worksheets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # -- each worksheet spans 10 x 10 = 100 cells --
    column = {(row, 1): f"r{row}" for row in range(1, 10)}
    file_path = _write_xlsx(
        tmp_path, {"One": {**column, (10, 10): "b"}, "Two": {**column, (10, 10): "d"}}
    )

    monkeypatch.setenv("XLSX_MAX_CELLS", "200")
    assert partition_xlsx(file_path)

    monkeypatch.setenv("XLSX_MAX_CELLS", "199")
    with pytest.raises(UnprocessableEntityError, match="worksheet 'Two'"):
        partition_xlsx(file_path)


@pytest.mark.parametrize(("max_cells", "raises"), [("1", True), (None, False)])
def test_partition_xlsx_applies_the_cell_limit_to_xls_files(
    max_cells: str | None, raises: bool, monkeypatch: pytest.MonkeyPatch
):
    if max_cells is None:
        monkeypatch.delenv("XLSX_MAX_CELLS", raising=False)
    else:
        monkeypatch.setenv("XLSX_MAX_CELLS", max_cells)

    if raises:
        with pytest.raises(UnprocessableEntityError, match="XLSX_MAX_CELLS"):
            partition_xlsx(example_doc_path("tests-example.xls"))
    else:
        assert partition_xlsx(example_doc_path("tests-example.xls"))


def test_partition_xlsx_keeps_cell_text_that_pandas_reads_as_missing_by_default():
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    for row in (
        ["Item", "Status"],
        ["Pear", "N/A"],
        ["Fig", "NA"],
        ["Plum", "null"],
        ["Kiwi", "None"],
    ):
        worksheet.append(row)
    file = io.BytesIO()
    workbook.save(file)

    (table,) = partition_xlsx(file=file)

    assert table.text == "Item Status\n\nPear N/A\n\nFig NA\n\nPlum null\n\nKiwi None"
    assert "<td>N/A</td>" in table.metadata.text_as_html


def _budget_workbook_file() -> io.BytesIO:
    """A workbook whose last row totals the two above it with a SUM formula.

    openpyxl stores the formula without a computed result, the way the issue-#4637 files are
    written.
    """
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    for row in (["Item", "Amount"], ["Rent", 1000], ["Power", 450], ["Total", "=SUM(B2:B3)"]):
        worksheet.append(row)
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)
    return file


def test_partition_xlsx_warns_when_a_formula_cell_has_no_saved_result(
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=_budget_workbook_file())

    # -- the cell still reads as empty, so its row still falls out of the table --
    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_does_not_warn_when_the_formula_result_is_saved(
    caplog: pytest.LogCaptureFixture,
):
    # -- rewrite the workbook the way a calculating writer does, with the result in <v> --
    source = zipfile.ZipFile(_budget_workbook_file())
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as destination:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                content = content.replace(
                    b"<f>SUM(B2:B3)</f><v></v>", b"<f>SUM(B2:B3)</f><v>1450</v>"
                )
            destination.writestr(item, content)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        (table,) = partition_xlsx(file=file)

    assert table.text == "Item Amount\n\nRent 1000\n\nPower 450\n\nTotal 1450"
    assert "formula cell" not in caplog.text


def test_partition_xlsx_does_not_warn_when_the_workbook_has_no_formulas(
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(example_doc_path("stanley-cups.xlsx"))

    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_scans_sparse_sheets_by_their_cells_not_dimensions(
    caplog: pytest.LogCaptureFixture,
):
    # -- a value in the last grid cell stretches the sheet's dimensions to 16,384 columns by
    # -- 1,048,576 rows; a dimensions-driven scan visits billions of empty cells before
    # -- returning, a cell-driven one only the nine populated ones. A formula on another
    # -- worksheet gets its own warning.
    workbook = openpyxl.Workbook()
    sheet_one = workbook.active
    for row in (["Item", "Amount"], ["Rent", 1000], ["Power", 450], ["Total", "=SUM(B2:B3)"]):
        sheet_one.append(row)
    sheet_one["XFD1048576"] = "far"
    sheet_two = workbook.create_sheet("Rates")
    sheet_two["A1"] = "=1+1"
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=file)

    assert any(isinstance(e, Table) for e in elements)
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text
    assert "worksheet 'Rates': 1 formula cell(s) have no saved result" in caplog.text
    assert "A1" in caplog.text


def test_partition_xlsx_formula_warning_names_a_bounded_sample_of_a_large_formula_count(
    caplog: pytest.LogCaptureFixture,
):
    # -- a template holding many formulas without results extracts almost nothing; the warning
    # -- carries the full count but names only the first ten cells --
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["Metric"])
    for row_num in range(2, 202):
        worksheet.cell(row=row_num, column=1, value=f"=A{row_num - 1}+1")
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=file)

    assert "worksheet 'Sheet': 200 formula cell(s) have no saved result" in caplog.text
    assert "A2, A3, A4, A5, A6, A7, A8, A9, A10, A11 and 190 more" in caplog.text


def test_partition_xlsx_formula_warning_skips_styled_blank_cells(
    caplog: pytest.LogCaptureFixture,
):
    # -- styled blanks are stored as value-less cells; they are neither formulas nor results --
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["Item", "Amount"])
    worksheet.append(["Rent", "=1000+0"])
    bold = openpyxl.styles.Font(bold=True)
    for row_num in range(3, 103):
        for col_num in range(1, 21):
            worksheet.cell(row=row_num, column=col_num).font = bold
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)
    source = zipfile.ZipFile(file)
    with_result = io.BytesIO()
    with zipfile.ZipFile(with_result, "w") as destination:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                content = content.replace(b"<f>1000+0</f><v></v>", b"<f>1000+0</f><v>1000</v>")
            destination.writestr(item, content)
    with_result.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=with_result)

    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_reads_no_external_link_parts(
    caplog: pytest.LogCaptureFixture,
):
    # -- an external-link relationship whose part is missing from the package: loading links
    # -- would fail or buy an unbounded cache, so the diagnostic must not touch them --
    source = zipfile.ZipFile(_budget_workbook_file())
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as destination:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/workbook.xml":
                content = content.replace(
                    b"</workbook>",
                    b"<externalReferences><externalReference"
                    b' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
                    b'relationships" r:id="rId99"/></externalReferences></workbook>',
                )
            if item.filename == "xl/_rels/workbook.xml.rels":
                content = content.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/'
                    b'officeDocument/2006/relationships/externalLink"'
                    b' Target="externalLinks/externalLink1.xml"/></Relationships>',
                )
            destination.writestr(item, content)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=file)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def _repackaged(
    file: io.BytesIO, rewrites: dict[str, Callable[[bytes], tuple[str, bytes]]]
) -> io.BytesIO:
    """The workbook in `file` with each named member passed through its rewrite.

    A rewrite returns the member's new name and content, so a part can be moved as well as
    rewritten.
    """
    source = zipfile.ZipFile(file)
    repackaged = io.BytesIO()
    with zipfile.ZipFile(repackaged, "w") as destination:
        for item in source.infolist():
            name, content = item.filename, source.read(item.filename)
            if name in rewrites:
                name, content = rewrites[name](content)
            destination.writestr(name, content)
    repackaged.seek(0)
    return repackaged


def test_partition_xlsx_formula_warning_survives_a_comment_and_diagnoses_later_sheets(
    caplog: pytest.LogCaptureFixture,
):
    # -- a comment or processing instruction is not an element, so reading one as a cell took
    # -- down the diagnostic for the rest of the workbook, not just the sheet holding it --
    workbook = openpyxl.Workbook()
    sheet_one = workbook.active
    sheet_one.append(["Item", "Amount"])
    sheet_one.append(["Total", "=SUM(B1:B1)"])
    workbook.create_sheet("Rates")["A1"] = "=1+1"
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    annotated = _repackaged(
        file,
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(b'<row r="1">', b'<row r="1"><!-- totals below --><?calc off?>'),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=annotated)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "worksheet 'Rates': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_reads_a_namespace_prefixed_worksheet(
    caplog: pytest.LogCaptureFixture,
):
    # -- the same worksheet spelled with an explicit prefix holds no literal "<f" bytes, so a
    # -- byte search that finds none of them has proved nothing --
    def with_prefixed_tags(content: bytes) -> tuple[str, bytes]:
        content = content.replace(
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"',
            b'<x:worksheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"',
        )
        for tag in (b"worksheet", b"sheetData", b"row", b"c", b"f", b"v", b"is", b"t"):
            for opening, closing in (
                (b"<" + tag + b">", b"<x:" + tag + b">"),
                (b"<" + tag + b" ", b"<x:" + tag + b" "),
                (b"</" + tag + b">", b"</x:" + tag + b">"),
            ):
                content = content.replace(opening, closing)
        return "xl/worksheets/sheet1.xml", content

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(
            file=_repackaged(
                _budget_workbook_file(), {"xl/worksheets/sheet1.xml": with_prefixed_tags}
            )
        )

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_formula_warning_reads_a_utf_16_encoded_worksheet(
    caplog: pytest.LogCaptureFixture,
):
    # -- UTF-16 pads every character, so the formula tag's bytes never appear next to each other
    def as_utf_16(content: bytes) -> tuple[str, bytes]:
        declared = content.decode("utf-8").replace('encoding="UTF-8"', 'encoding="UTF-16"')
        return "xl/worksheets/sheet1.xml", declared.encode("utf-16")

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(
            file=_repackaged(_budget_workbook_file(), {"xl/worksheets/sheet1.xml": as_utf_16})
        )

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_formula_warning_follows_a_worksheet_outside_the_usual_directory(
    caplog: pytest.LogCaptureFixture,
):
    # -- readers follow the relationship wherever it points, so recognizing a worksheet by the
    # -- directory in its name left this workbook undiagnosed although it partitions normally --
    relocated = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: ("xl/sheets/sheet1.xml", content),
            "xl/_rels/workbook.xml.rels": lambda content: (
                "xl/_rels/workbook.xml.rels",
                content.replace(
                    b'Target="/xl/worksheets/sheet1.xml"', b'Target="sheets/sheet1.xml"'
                ),
            ),
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=relocated)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_finds_a_relocated_workbook_part(
    caplog: pytest.LogCaptureFixture,
):
    # -- the package manifest names the workbook part, so a writer may call it anything; reading
    # -- the conventional path left this workbook's relationships unreadable and undiagnosed --
    relocated = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: ("xl/book.xml", content),
            "xl/_rels/workbook.xml.rels": lambda content: ("xl/_rels/book.xml.rels", content),
            "[Content_Types].xml": lambda content: (
                "[Content_Types].xml",
                content.replace(b'PartName="/xl/workbook.xml"', b'PartName="/xl/book.xml"'),
            ),
            "_rels/.rels": lambda content: (
                "_rels/.rels",
                content.replace(b'Target="xl/workbook.xml"', b'Target="xl/book.xml"'),
            ),
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=relocated)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_resolves_a_worksheet_against_the_workbook_part(
    caplog: pytest.LogCaptureFixture,
):
    # -- a relative worksheet target resolves against the directory holding the workbook part,
    # -- which is not always `xl/`; assuming it was pointed the diagnostic at nothing --
    relocated = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: ("book/workbook.xml", content),
            "xl/worksheets/sheet1.xml": lambda content: ("book/sheets/sheet1.xml", content),
            "xl/_rels/workbook.xml.rels": lambda content: (
                "book/_rels/workbook.xml.rels",
                content.replace(
                    b'Target="/xl/worksheets/sheet1.xml"', b'Target="sheets/sheet1.xml"'
                ),
            ),
            "[Content_Types].xml": lambda content: (
                "[Content_Types].xml",
                content.replace(
                    b'PartName="/xl/workbook.xml"', b'PartName="/book/workbook.xml"'
                ).replace(
                    b'PartName="/xl/worksheets/sheet1.xml"',
                    b'PartName="/book/sheets/sheet1.xml"',
                ),
            ),
            "_rels/.rels": lambda content: (
                "_rels/.rels",
                content.replace(b'Target="xl/workbook.xml"', b'Target="book/workbook.xml"'),
            ),
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=relocated)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_keeps_quiet_about_a_cached_empty_string(
    caplog: pytest.LogCaptureFixture,
):
    # -- a string formula can compute the empty string, and a calculating writer caches it as an
    # -- empty <v> under a string cell type; recalculating would not recover anything --
    cached_blank = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(
                    b'<c r="B4"><f>SUM(B2:B3)</f><v></v></c>',
                    b'<c r="B4" t="str"><f>IF(B2=0,"",B2)</f><v></v></c>',
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=cached_blank)

    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_keeps_quiet_about_a_cached_zero(
    caplog: pytest.LogCaptureFixture,
):
    # -- zero is a result like any other; only an absent or empty numeric cache is missing one --
    cached_zero = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(b"<f>SUM(B2:B3)</f><v></v>", b"<f>SUM(B2:B3)</f><v>0</v>"),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        (table,) = partition_xlsx(file=cached_zero)

    assert table.text == "Item Amount\n\nRent 1000\n\nPower 450\n\nTotal 0"
    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_retains_no_worksheet_xml_outside_the_rows(
    caplog: pytest.LogCaptureFixture,
):
    # -- a sheet can carry megabytes of merge, formatting or extension XML around a handful of
    # -- populated rows; the diagnostic parses into a target that builds no tree, so none of it
    # -- is retained while the DataFrames are already resident --
    padded = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(
                    b"</sheetData>",
                    b"</sheetData><mergeCells>"
                    + b'<mergeCell ref="Z1:Z2"/>' * 50_000
                    + b"</mergeCells>",
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=padded)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_the_part_reader_releases_the_elements_it_does_not_match():
    # -- the diagnostic reads a manifest for a handful of attributes, but a writer may put
    # -- megabytes of extension content in the same part. Filtering the parser's events to the
    # -- wanted name left everything else built and resident until the parse ended, and the
    # -- diagnostic runs once the worksheet frames are already in memory, so that added to the
    # -- peak rather than replacing it. Padding the part before <sheets> makes the retention
    # -- observable from inside the loop: an element is now released as the parse passes it,
    # -- matched or not, so the tree never grows with the padding --
    filler = b'<ext uri="{PAD}"><t>x</t></ext>'
    padded = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(b"<sheets>", b"<extLst>" + filler * 500 + b"</extLst><sheets>"),
            )
        },
    )

    with zipfile.ZipFile(padded) as zip_file:
        resident = [
            sum(1 for _ in sheet.getroottree().getroot().iter())
            for sheet in _iter_part_elements(zip_file, "xl/workbook.xml", "sheet")
        ]

    assert resident
    # -- 500 <ext> of two elements each; retaining them put the count past 1,000 --
    assert max(resident) < 50


def test_the_part_reader_releases_the_comments_and_instructions_it_passes():
    # -- a comment and a processing instruction raise no end event, so the loop that releases
    # -- each element as the parse passes it never saw them, and clearing an element's
    # -- preceding siblings only reaches those sharing its parent. A run of them among the
    # -- workbook's own children therefore stayed attached to the root for the whole parse,
    # -- which is where the sheet list is read from. The parser drops both now --
    filler = b"<!--" + b"p" * 200 + b"--><?pad " + b"p" * 200 + b"?>"
    padded = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(b"<sheets>", filler * 500 + b"<sheets>").replace(
                    b"</sheets>", b"</sheets>" + filler * 500
                ),
            )
        },
    )

    with zipfile.ZipFile(padded) as zip_file:
        resident = [
            sum(1 for _ in sheet.getroottree().getroot().iter())
            for sheet in _iter_part_elements(
                zip_file,
                "xl/workbook.xml",
                "sheet",
                namespaces=_SPREADSHEET_NAMESPACES,
                ancestry=("workbook", "sheets"),
            )
        ]

    # -- the first yield is the one that matters: the padding ahead of <sheets> is already
    # -- parsed by then, and nothing later in the loop can release it --
    assert resident
    # -- 500 comments and 500 instructions before the sheet list; retaining them put the
    # -- count past 1,000 --
    assert resident[0] < 50
    assert max(resident) < 50


def test_partition_xlsx_formula_warning_ignores_sheet_records_inside_an_extension(
    caplog: pytest.LogCaptureFixture,
):
    # -- a sheet record was matched on its local name alone, so an extension carrying one --
    # -- which may name a worksheet the package really holds -- had it read as the workbook's
    # -- own. That scanned the worksheet a second time and warned about it again under
    # -- whatever name the extension gave it. Discovery now follows workbook/sheets/sheet in
    # -- the SpreadsheetML namespace --
    foreign = (
        b'<extLst><ext uri="{B4C8D5F1}">'
        b"<sheets><sheet"
        b' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        b' name="Impostor" sheetId="9" r:id="rId1"/></sheets>'
        b"</ext></extLst>"
    )
    workbook = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(b"</workbook>", foreign + b"</workbook>"),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=workbook)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert caplog.text.count("formula cell(s) have no saved result") == 1
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "Impostor" not in caplog.text


def test_partition_xlsx_formula_warning_reads_the_relationship_id_not_an_extension_id(
    caplog: pytest.LogCaptureFixture,
):
    # -- a sheet record's relationship was taken from the first attribute whose local name was
    # -- `id`, whatever vocabulary it belonged to. An extension is free to put one of its own
    # -- on a legitimate record, and where it came first the diagnostic scanned whatever part
    # -- that named: here the second worksheet twice, under both titles, leaving the first
    # -- worksheet's uncached formula unreported. Only the relationship namespace is read now --
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    for row in (["Item", "Amount"], ["Rent", 1000], ["Power", 450], ["Total", "=SUM(B2:B3)"]):
        worksheet.append(row)
    workbook.create_sheet("Rates")["A1"] = "=1+1"
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    # -- rId2 is the second worksheet's own relationship, so the extension's id names a part
    # -- that really is in the package: a wrong pick reads as a plausible result --
    with_extension_id = _repackaged(
        file,
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(
                    b'name="Sheet" sheetId="1" state="visible" r:id="rId1"',
                    b'xmlns:ext="http://example.com/extension" name="Sheet" sheetId="1"'
                    b' state="visible" ext:id="rId2" r:id="rId1"',
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=with_extension_id)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "empty: B4" in caplog.text
    assert "worksheet 'Rates': 1 formula cell(s) have no saved result" in caplog.text


@pytest.mark.parametrize("before_the_sheet_list", [True, False])
def test_partition_xlsx_formula_warning_refuses_a_workbook_declaring_a_dtd(
    before_the_sheet_list: bool, caplog: pytest.LogCaptureFixture
):
    # -- the parser resolves no entity, but an unresolved reference is still built as a node,
    # -- and a node that is not an element raises no end event for the loop that releases what
    # -- the parse has passed. A run of them after the part's last element child therefore sat
    # -- on the root until the parse ended, while the worksheet frames were already resident.
    # -- A declaration is refused instead, which costs the diagnostic and nothing else --
    entity = b'<!DOCTYPE workbook [<!ENTITY padding "' + b"A" * 1_000 + b'">]>'
    references = b"&padding;" * 500
    # -- a reference ahead of the sheet list is released when the list ends; one behind it has
    # -- no element end event left to follow, which is the case the cleanup loop cannot reach --
    if before_the_sheet_list:
        anchor, padded = b"<sheets>", references + b"<sheets>"
    else:
        anchor, padded = b"</sheets>", b"</sheets>" + references
    with_dtd = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                entity + content.replace(anchor, padded, 1),
            )
        },
    )

    with caplog.at_level(logging.DEBUG, logger="unstructured"):
        elements = partition_xlsx(file=with_dtd)

    # -- the partitioned output is what the same workbook gives without the declaration --
    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "formula cell(s) have no saved result" not in caplog.text
    assert "formula-cell diagnostic failed" in caplog.text


def test_partition_xlsx_formula_warning_reads_a_workbook_padded_after_its_sheet_list(
    caplog: pytest.LogCaptureFixture,
):
    # -- the same padding where a writer actually puts it. Nothing after <sheets> reaches the
    # -- loop above, so this covers the diagnostic end to end instead: the sheet list is still
    # -- read and the worksheet still diagnosed with the ignored content in the way --
    filler = b'<ext uri="{PAD}"><t>' + b"9" * 2_000 + b"</t></ext>"
    padded = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(
                    b"</workbook>", b"<extLst>" + filler * 2_000 + b"</extLst></workbook>"
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=padded)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_reads_past_a_nested_sheet_data(
    caplog: pytest.LogCaptureFixture,
):
    # -- an extension list inherits the worksheet's default namespace, so SpreadsheetML nested
    # -- in one is indistinguishable from the real thing by name. Recognizing <sheetData> at any
    # -- depth let such a copy end row tracking when it closed, and every row after it -- the
    # -- uncached formula in B4 among them -- went unread. The sheet data is now recognized only
    # -- as the worksheet's own child --
    nested = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(
                    b'<c r="A2" t="inlineStr"><is><t>Rent</t></is></c>',
                    b'<c r="A2" t="inlineStr"><is><t>Rent</t></is>'
                    b'<extLst><ext uri="{FCE6A71B}">'
                    b'<sheetData><row r="1"><c r="A1"/></row></sheetData>'
                    b"</ext></extLst></c>",
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=nested)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_formula_warning_counts_no_cell_outside_a_row(
    caplog: pytest.LogCaptureFixture,
):
    # -- the same depth matching one level down: a cell was recognized two levels below the
    # -- sheet data, whatever stood between, so a formula in an extension list the sheet data
    # -- carried was reported as a worksheet cell. A cell is now a row's own child --
    foreign_cell = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(
                    b'<sheetData><row r="1">',
                    b'<sheetData><extLst><c r="ZZ99"><f>1+1</f></c></extLst><row r="1">',
                ),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=foreign_cell)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "ZZ99" not in caplog.text


def test_partition_xlsx_formula_warning_reads_a_row_numbered_as_a_float(
    caplog: pytest.LogCaptureFixture,
):
    # -- openpyxl reads an integer-valued float as a row number, so a workbook spelled that way
    # -- partitions; int() on the attribute raised instead, and the per-sheet handler then
    # -- skipped the rest of the sheet, formula and all --
    float_row = _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(b'<row r="1">', b'<row r="1.0">'),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=float_row)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def _cell_rewrite(replacement: bytes) -> io.BytesIO:
    """The budget workbook with its formula cell replaced by `replacement`."""
    return _repackaged(
        _budget_workbook_file(),
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(b'<c r="B4"><f>SUM(B2:B3)</f><v></v></c>', replacement),
            )
        },
    )


def test_partition_xlsx_formula_warning_reads_past_a_foreign_cell_value(
    caplog: pytest.LogCaptureFixture,
):
    # -- a cell may carry an extension list, whose contents belong to another vocabulary and can
    # -- use the same local names. Reading a foreign <v> as the cached result let an extension
    # -- silence the warning for a cell that still has no saved value.
    with_extension = _cell_rewrite(
        b'<c r="B4"><f>SUM(B2:B3)</f><v></v>'
        b'<extLst><ext uri="{FCE6A71B}" xmlns:x14="http://example.invalid/x14">'
        b"<x14:v>999</x14:v></ext></extLst></c>"
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=with_extension)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_formula_warning_retains_no_extension_text(
    caplog: pytest.LogCaptureFixture,
):
    # -- extension content is not bounded by the coordinate sample or the cell count, so reading
    # -- its text into the cell's value accumulated it; the diagnostic now keeps only whether a
    # -- cached value holds any text at all.
    with_bulky_extension = _cell_rewrite(
        b'<c r="B4"><f>SUM(B2:B3)</f><v></v>'
        b'<extLst><ext uri="{FCE6A71B}" xmlns:x14="http://example.invalid/x14">'
        b"<x14:v>" + b"9" * 2_000_000 + b"</x14:v></ext></extLst></c>"
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=with_bulky_extension)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_reports_an_empty_shared_string_cache(
    caplog: pytest.LogCaptureFixture,
):
    # -- a t="s" cell's <v> is an index into the shared-string table, so an empty one indexes
    # -- nothing and the result is missing. Only a t="str" cell caches a calculated string, and
    # -- only there is an empty <v> the result itself.
    empty_index = _cell_rewrite(b'<c r="B4" t="s"><f>INDEX(A:A,1)</f><v></v></c>')

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=empty_index)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text
    assert "B4" in caplog.text


def test_partition_xlsx_formula_warning_reports_an_empty_inline_string_cache(
    caplog: pytest.LogCaptureFixture,
):
    # -- an inline string lives in <is>, so an empty <v> on such a cell caches nothing either --
    empty_inline = _cell_rewrite(b'<c r="B4" t="inlineStr"><f>A1&amp;""</f><v></v></c>')

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=empty_inline)

    assert "worksheet 'Sheet': 1 formula cell(s) have no saved result" in caplog.text


_SHARED_STRINGS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)
_SHARED_STRINGS_RELATIONSHIP = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"
)


def _shared_string_workbook(strings: list[str], cell_xml: bytes) -> io.BytesIO:
    """The budget workbook given a shared-string table, its formula cell replaced.

    openpyxl writes every string inline, so a `t="s"` cell has to be assembled: the table part,
    the workbook relationship that names it, and the content-type override all have to be there
    for a reader to resolve an index.
    """
    source = zipfile.ZipFile(_budget_workbook_file())
    table = (
        '<?xml version="1.0"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        f' count="{len(strings)}" uniqueCount="{len(strings)}">'
        + "".join(f"<si><t>{string}</t></si>" for string in strings)
        + "</sst>"
    ).encode()

    repackaged = io.BytesIO()
    with zipfile.ZipFile(repackaged, "w") as destination:
        for item in source.infolist():
            name, content = item.filename, source.read(item.filename)
            if name == "xl/worksheets/sheet1.xml":
                content = content.replace(b'<c r="B4"><f>SUM(B2:B3)</f><v></v></c>', cell_xml)
            elif name == "xl/_rels/workbook.xml.rels":
                content = content.replace(
                    b"</Relationships>",
                    f'<Relationship Id="rIdSst" Type="{_SHARED_STRINGS_RELATIONSHIP}"'
                    ' Target="sharedStrings.xml"/></Relationships>'.encode(),
                )
            elif name == "[Content_Types].xml":
                content = content.replace(
                    b"</Types>",
                    f'<Override PartName="/xl/sharedStrings.xml"'
                    f' ContentType="{_SHARED_STRINGS_CONTENT_TYPE}"/></Types>'.encode(),
                )
            destination.writestr(name, content)
        destination.writestr("xl/sharedStrings.xml", table)
    repackaged.seek(0)
    return repackaged


def test_partition_xlsx_formula_warning_keeps_quiet_about_a_zero_shared_string_index(
    caplog: pytest.LogCaptureFixture,
):
    # -- zero is a valid index, and the falsy one, so it has to read as a saved result --
    first_index = _shared_string_workbook(
        ["Alpha"], b'<c r="B4" t="s"><f>INDEX(A:A,1)</f><v>0</v></c>'
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        (table,) = partition_xlsx(file=first_index)

    assert table.text == "Item Amount\n\nRent 1000\n\nPower 450\n\nTotal Alpha"
    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_keeps_quiet_about_an_index_naming_an_empty_string(
    caplog: pytest.LogCaptureFixture,
):
    # -- the entry an index names may itself be the empty string, which is a saved result; the
    # -- index is present, so the diagnostic never has to read the table to know that --
    with_empty_entry = _shared_string_workbook(
        ["Alpha", ""], b'<c r="B4" t="s"><f>IF(1,"",A2)</f><v>1</v></c>'
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=with_empty_entry)

    # -- the cell does read as empty, and its row does fall out, but recalculating would not
    # -- change that: the empty string is the result the writer saved --
    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_keeps_quiet_about_a_cached_inline_string(
    caplog: pytest.LogCaptureFixture,
):
    # -- an inline string's <is> is the cached result, so a cell holding one needs no warning --
    cached_inline = _cell_rewrite(
        b'<c r="B4" t="inlineStr"><f>A1&amp;""</f><is><t>Total</t></is></c>'
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=cached_inline)

    assert "formula cell" not in caplog.text


def test_partition_xlsx_formula_warning_refuses_a_worksheet_carrying_a_dtd(
    caplog: pytest.LogCaptureFixture,
):
    # -- lxml resolves internal entities by default, and does so for a parse target whatever the
    # -- parser is told, so a worksheet declaring a DTD could expand text this second pass reads
    # -- after the DataFrames are already resident. A worksheet has no use for a DTD, so one is
    # -- refused; the sheet goes undiagnosed and the rest of the workbook does not.
    workbook = openpyxl.Workbook()
    sheet_one = workbook.active
    sheet_one.append(["Item", "Amount"])
    sheet_one.append(["Total", "=SUM(B1:B1)"])
    workbook.create_sheet("Rates")["A1"] = "=1+1"
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    entity = b'<!DOCTYPE worksheet [<!ENTITY padding "' + b"A" * 1_000 + b'">]>'
    with_dtd = _repackaged(
        file,
        {
            "xl/worksheets/sheet1.xml": lambda content: (
                "xl/worksheets/sheet1.xml",
                content.replace(b"<worksheet", entity + b"<worksheet", 1),
            )
        },
    )

    with caplog.at_level(logging.DEBUG, logger="unstructured"):
        elements = partition_xlsx(file=with_dtd)

    assert elements == [Table("Item Amount"), Title("Total")]
    assert "formula-cell diagnostic failed on worksheet 'Sheet'" in caplog.text
    assert "worksheet 'Sheet': 1 formula cell(s)" not in caplog.text
    assert "worksheet 'Rates': 1 formula cell(s) have no saved result" in caplog.text


def test_partition_xlsx_formula_warning_escapes_control_characters_in_a_worksheet_title(
    caplog: pytest.LogCaptureFixture,
):
    # -- openpyxl's title validation allows a newline and a tab, and the title reaches the log
    # -- message; unescaped, one warning reads as several records in a plain-text log sink --
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "Q1\n2026 WARNING forged\tline"
    worksheet.append(["Item", "Amount"])
    worksheet.append(["Total", "=SUM(B1:B1)"])
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=file)

    (record,) = [r for r in caplog.records if "formula cell(s)" in r.getMessage()]
    message = record.getMessage()
    assert "\n" not in message
    assert "\t" not in message
    assert "worksheet 'Q1\\x0a2026 WARNING forged\\x09line'" in message


def test_partition_xlsx_formula_warning_bounds_a_long_worksheet_title(
    caplog: pytest.LogCaptureFixture,
):
    # -- a workbook can name a worksheet far past the 31 characters Excel allows, and the
    # -- read-only reader keeps the name as written, so an unbounded title went into one
    # -- warning per affected sheet --
    long_title = "Budget " * 400
    workbook_with_a_long_title = _repackaged(
        _budget_workbook_file(),
        {
            "xl/workbook.xml": lambda content: (
                "xl/workbook.xml",
                content.replace(b'name="Sheet"', f'name="{long_title}"'.encode()),
            )
        },
    )

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        elements = partition_xlsx(file=workbook_with_a_long_title)

    assert elements == [Table("Item Amount\n\nRent 1000\n\nPower 450"), Title("Total")]
    (record,) = [r for r in caplog.records if "formula cell(s)" in r.getMessage()]
    message = record.getMessage()
    assert "worksheet 'Budget Budget Budget Budget Bud...'" in message
    assert len(message) < 200
    assert "B4" in message


def test_partition_xlsx_formula_warning_escapes_line_separators_in_a_worksheet_title(
    caplog: pytest.LogCaptureFixture,
):
    # -- NEL and the two Unicode separators are not C0 characters, but `str.splitlines` breaks
    # -- on all three, so a title holding one still split a record in a line-oriented log --
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "Q1\u20282026\u20292027\u00853"
    worksheet.append(["Item", "Amount"])
    worksheet.append(["Total", "=SUM(B1:B1)"])
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    with caplog.at_level(logging.WARNING, logger="unstructured"):
        partition_xlsx(file=file)

    (record,) = [r for r in caplog.records if "formula cell(s)" in r.getMessage()]
    message = record.getMessage()
    assert len(message.splitlines()) == 1
    assert "worksheet 'Q1\\u20282026\\u20292027\\x853'" in message


# ================================================================================================
# OTHER ARGS
# ================================================================================================


# -- `find_subtable` -----------------------------------------------------------------------------


def test_partition_xlsx_with_find_subtables_False_emits_one_Table_element_per_worksheet():
    elements = partition_xlsx("example-docs/stanley-cups.xlsx", find_subtable=False)
    assert elements == [
        Table(
            "Stanley Cups\n\nTeam Location Stanley Cups\n\nBlues STL 1\n\nFlyers PHI 2\n\n"
            "Maple Leafs TOR 13"
        ),
        Table(
            "Stanley Cups Since 67\n\nTeam Location Stanley Cups\n\nBlues STL 1\n\nFlyers PHI 2\n\n"
            "Maple Leafs TOR 0"
        ),
    ]


@pytest.mark.parametrize("infer_table_structure", [True, False])
@pytest.mark.parametrize("find_subtable", [True, False])
def test_partition_xlsx_emits_no_element_for_a_blank_worksheet(
    find_subtable: bool, infer_table_structure: bool
):
    workbook = openpyxl.Workbook()
    workbook.active.title = "Empty"
    data_sheet = workbook.create_sheet("Data")
    data_sheet.append(["Team", "Cups"])
    data_sheet.append(["Blues", 1])
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    elements = partition_xlsx(
        file=file, find_subtable=find_subtable, infer_table_structure=infer_table_structure
    )

    assert elements == [Table("Team Cups\n\nBlues 1")]
    assert elements[0].metadata.page_name == "Data"
    assert elements[0].metadata.page_number == 2


def test_partition_xlsx_with_find_subtable_False_keeps_a_header_only_worksheet():
    workbook = openpyxl.Workbook()
    workbook.active.append(["Team", "Cups"])
    file = io.BytesIO()
    workbook.save(file)
    file.seek(0)

    elements = partition_xlsx(file=file, find_subtable=False, include_header=True)

    assert elements == [Table("Team Cups")]


def test_partition_xlsx_with_find_subtables_False_and_infer_table_structure_False_works():
    elements = partition_xlsx(
        "example-docs/stanley-cups.xlsx", find_subtable=False, infer_table_structure=False
    )
    assert elements == [
        Table(
            "Stanley Cups\n\nTeam Location Stanley Cups\n\nBlues STL 1\n\nFlyers PHI 2\n\n"
            "Maple Leafs TOR 13"
        ),
        Table(
            "Stanley Cups Since 67\n\nTeam Location Stanley Cups\n\nBlues STL 1\n\nFlyers PHI 2\n\n"
            "Maple Leafs TOR 0"
        ),
    ]
    assert all(e.metadata.text_as_html is None for e in elements)


@pytest.mark.parametrize("find_subtable", [True, False])
@pytest.mark.parametrize("include_header", [True, False])
def test_partition_xlsx_reads_a_line_break_or_tab_in_a_cell_as_whitespace(
    tmp_path: Path, find_subtable: bool, include_header: bool
):
    file_path = _write_xlsx(
        tmp_path,
        {
            "Sheet": {
                (1, 1): "Item",
                (1, 2): "Notes",
                (2, 1): "Widget",
                (2, 2): "first line\nsecond line",
                (3, 1): "Gadget\tA",
                (3, 2): "a\r\nb",
            }
        },
    )

    (table,) = partition_xlsx(file_path, find_subtable=find_subtable, include_header=include_header)

    assert table.text == "Item Notes\n\nWidget first line second line\n\nGadget A a b"
    assert table.metadata.text_as_html is not None
    assert "\\n" not in table.metadata.text_as_html
    assert "\\t" not in table.metadata.text_as_html
    assert "\\r" not in table.metadata.text_as_html
    assert "<td>first line second line</td>" in table.metadata.text_as_html
    assert "<td>Gadget A</td>" in table.metadata.text_as_html


@pytest.mark.parametrize(
    ("cells", "expected_text", "expected_html"),
    [
        # -- literal backslash sequences stay literal beside real line breaks and tabs --
        (
            {(1, 1): "A", (1, 2): "B", (2, 1): "a\nb\tc", (2, 2): r"path\nfile\tname"},
            "A B\n\na b c path\\nfile\\tname",
            r"<tr><td>a b c</td><td>path\nfile\tname</td></tr>",
        ),
        # -- a cell holding only a line break renders as an empty cell --
        (
            {(1, 1): "A", (1, 2): "B", (2, 1): "x", (2, 2): "\n"},
            "A B\n\nx",
            "<tr><td>x</td><td/></tr>",
        ),
        # -- a wrapped header cell is joined with a space like a body cell --
        (
            {(1, 1): "Unit\nprice", (1, 2): "Qty", (2, 1): "3", (2, 2): "4"},
            "Unit price Qty\n\n3 4",
            "<tr><td>Unit price</td><td>Qty</td></tr>",
        ),
    ],
    ids=["literal-backslash", "control-only-cell", "wrapped-header"],
)
def test_partition_xlsx_cell_whitespace_edge_cases(
    tmp_path: Path, cells: dict[tuple[int, int], Any], expected_text: str, expected_html: str
):
    file_path = _write_xlsx(tmp_path, {"Sheet": cells})

    (table,) = partition_xlsx(file_path, include_header=True)

    assert table.text == expected_text
    assert table.metadata.text_as_html is not None
    assert expected_html in table.metadata.text_as_html


# ------------------------------------------------------------------------------------------------
# UNIT TESTS
# ------------------------------------------------------------------------------------------------
# These test components used by `partition_xlsx()` in isolation such that all edge cases can be
# exercised.
# ------------------------------------------------------------------------------------------------


def _write_generated_xlsx(tmp_path: Path, rows: list[list[Any]]) -> Path:
    xlsx_path = tmp_path / "generated.xlsx"
    pd.DataFrame(rows).to_excel(xlsx_path, index=False, header=False)
    return xlsx_path


class Describe_XlsxPartitionerOptions:
    """Unit-test suite for `unstructured.partition.xlsx._XlsxPartitionerOptions` objects."""

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_find_subtables_within_each_worksheet_or_return_table_per_worksheet(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["find_subtable"] = arg_value
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts.find_subtable is arg_value

    @pytest.mark.parametrize(("arg_value", "expected_value"), [(True, 0), (False, None)])
    def it_knows_the_header_row_index_for_Pandas(
        self, arg_value: bool, expected_value: int | None, opts_args: dict[str, Any]
    ):
        opts_args["include_header"] = arg_value
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts.header_row_idx == expected_value

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_include_column_headings_in_Table_text_as_html(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["include_header"] = arg_value
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts.include_header is arg_value

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_include_text_as_html_in_Table_metadata(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["infer_table_structure"] = arg_value
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts.infer_table_structure is arg_value

    # -- .last_modified --------------------------------------------------------------------------

    def it_gets_last_modified_from_the_filesystem_when_a_path_is_provided(
        self, opts_args: dict[str, Any], get_last_modified_date_: Mock
    ):
        filesystem_last_modified = "2024-04-02T20:32:35"
        opts_args["file_path"] = "a/b/spreadsheet.xlsx"
        get_last_modified_date_.return_value = filesystem_last_modified
        opts = _XlsxPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        get_last_modified_date_.assert_called_once_with("a/b/spreadsheet.xlsx")
        assert last_modified == filesystem_last_modified

    def but_it_falls_back_to_None_for_the_last_modified_date_when_no_file_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        file = io.BytesIO(b"abcdefg")
        opts_args["file"] = file
        opts = _XlsxPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        assert last_modified is None

    # -- .metadata_file_path ---------------------------------------------------------------------

    def it_uses_the_file_path_argument_when_provided(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = "x/y/z.xlsx"
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts.metadata_file_path == "x/y/z.xlsx"

    # -- ._excel_engine ---------------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("file_name", "expected_value"),
        [("stanley-cups.xlsx", "openpyxl"), ("tests-example.xls", "xlrd")],
    )
    def it_picks_the_Pandas_engine_from_the_file_signature(
        self, file_name: str, expected_value: str, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path(file_name)
        opts = _XlsxPartitionerOptions(**opts_args)

        assert opts._excel_engine == expected_value

    def but_it_rejects_a_file_that_is_neither_XLSX_nor_XLS(self, opts_args: dict[str, Any]):
        opts_args["file"] = io.BytesIO(b"not a spreadsheet")
        opts = _XlsxPartitionerOptions(**opts_args)

        with pytest.raises(UnprocessableEntityError, match="Not a valid XLSX or XLS file"):
            opts._excel_engine

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest):
        return function_mock(request, "unstructured.partition.xlsx.get_last_modified_date")

    @pytest.fixture()
    def opts_args(self) -> dict[str, Any]:
        """All default arguments for `_XlsxPartitionerOptions`.

        Individual argument values can be changed to suit each test. Makes construction of opts more
        compact for testing purposes.
        """
        return {
            "file_path": None,
            "file": None,
            "find_subtable": True,
            "include_header": False,
            "infer_table_structure": True,
        }


class Describe_ConnectedComponent:
    """Unit-test suite for `unstructured.partition.xlsx._ConnectedComponent` objects."""

    def it_knows_its_top_and_left_extents(self):
        component = _ConnectedComponent(pd.DataFrame(), {(0, 1), (2, 2), (1, 1), (2, 3), (1, 2)})

        assert component.min_x == 0
        assert component.max_x == 2

    def it_can_merge_with_another_component_to_make_a_new_component(self):
        df = pd.DataFrame()
        component = _ConnectedComponent(df, {(0, 1), (0, 2), (1, 1)})
        other = _ConnectedComponent(df, {(0, 4), (1, 3), (1, 4)})

        merged = component.merge(other)

        assert merged._worksheet is df
        assert merged._cell_coordinate_set == {(0, 1), (0, 2), (1, 1), (0, 4), (1, 3), (1, 4)}

    def it_can_extract_the_rectangular_subtable_containing_its_cells_from_the_worksheet(self):
        worksheet_df = pd.DataFrame(
            [["a", "b", "c"], [], ["d", "e"], ["f", "g"], [None, "h"], [], ["i"]],
            index=[0, 1, 2, 3, 4, 5, 6],
        )
        cell_coordinate_set = {(2, 0), (2, 1), (3, 0), (3, 1), (4, 1)}
        component = _ConnectedComponent(worksheet_df, cell_coordinate_set)

        subtable = component.subtable

        print(f"{subtable=}")
        pdt.assert_frame_equal(
            subtable, pd.DataFrame([["d", "e"], ["f", "g"], [None, "h"]], index=[2, 3, 4])
        )


class Describe_ConnectedComponents:
    """Unit-test suite for `unstructured.partition.xlsx._ConnectedComponents` objects."""

    @pytest.mark.parametrize("seed", range(20))
    def it_finds_the_same_components_as_a_full_grid_graph(self, seed: int):
        rng = np.random.default_rng(seed)
        n_rows, n_cols = rng.integers(1, 15, size=2)
        cells = np.where(rng.random((n_rows, n_cols)) < 0.4, "x", None)
        worksheet_df = pd.DataFrame(cells)

        components = _ConnectedComponents.from_worksheet_df(worksheet_df)

        # -- reference: every cell is a grid node, then the empty ones are removed --
        graph = nx.grid_2d_graph(n_rows, n_cols)
        graph.remove_nodes_from(tuple(rc) for rc in np.argwhere(worksheet_df.isna().to_numpy()))
        expected = _ConnectedComponents(worksheet_df)._merge_overlapping_tables(
            [_ConnectedComponent(worksheet_df, s) for s in nx.connected_components(graph)]
        )
        assert sorted(sorted(c._cell_coordinate_set) for c in components) == sorted(
            sorted(c._cell_coordinate_set) for c in expected
        )

    def it_treats_a_completely_empty_worksheet_as_having_no_components(self):
        # -- regression: `.notna().to_numpy()` on a 0x0 frame is float64, so the `&` in
        # -- `_connected_components` raised `TypeError: ufunc 'bitwise_and' not supported`; a
        # -- workbook with any empty sheet (e.g. a trailing blank `Sheet2`) failed to partition --
        components = _ConnectedComponents.from_worksheet_df(pd.DataFrame())

        assert list(components) == []


class Describe_iter_worksheet_shapes:
    """Unit-test suite for `unstructured.partition.xlsx._iter_worksheet_shapes()`."""

    @pytest.mark.parametrize(
        "file_name", ["stanley-cups.xlsx", "more-than-1k-cells.xlsx", "tests-example.xls"]
    )
    def it_measures_the_shape_read_for_each_worksheet(self, file_name: str):
        file_path = example_doc_path(file_name)
        self._assert_shapes_match_what_is_read(file_path)

    def and_it_measures_sparse_worksheets_with_trailing_empty_cells(self, tmp_path: Path):
        file_path = _write_xlsx(
            tmp_path,
            {
                "Sparse": {(3, 2): "a", (7, 5): 0, (12, 1): "b", (13, 9): ""},
                "Adjacent": {(1, 1): "a", (2, 1): "b", (4, 2): "c", (100_000, 3): "d"},
                "Leading": {(5, 1): 1, (6, 1): 2, (9, 2): 3},
                "Empty": {},
                "Blank": {(4, 4): ""},
            },
        )
        self._assert_shapes_match_what_is_read(file_path)

    def _assert_shapes_match_what_is_read(self, file_path: str):
        with open(file_path, "rb") as f:
            file_bytes = f.read()
        for find_subtable in (True, False):
            opts = _XlsxPartitionerOptions(
                file_path=file_path,
                file=None,
                find_subtable=find_subtable,
                include_header=False,
                infer_table_structure=True,
            )
            engine = opts._excel_engine
            # -- the last shape generated for each worksheet is its full shape --
            shapes = {
                name: (n_rows, n_cols)
                for _, name, n_rows, n_cols in _iter_worksheet_shapes(
                    file_bytes, engine, engine == "openpyxl" and find_subtable
                )
            }

            assert shapes == {name: df.shape for name, df in opts.sheets.items()}


class Describe_RowCompactingOpenpyxlReader:
    """Unit-test suite for `unstructured.partition.xlsx._RowCompactingOpenpyxlReader`."""

    def it_reads_each_run_of_empty_rows_as_one_empty_row(self, tmp_path: Path):
        file_path = _write_xlsx(
            tmp_path,
            {"Sheet": {(4, 1): "a", (5, 2): 1, (40, 1): "b", (41, 1): "c", (1_048_576, 3): "d"}},
        )

        df = _RowCompactingOpenpyxlReader(file_path).parse(sheet_name=None, header=None)["Sheet"]

        # -- except the leading run, which keeps two: one for a header row, one for the data --
        expected = pd.DataFrame(
            [
                [None, None, None],
                [None, None, None],
                ["a", None, None],
                [None, 1, None],
                [None, None, None],
                ["b", None, None],
                ["c", None, None],
                [None, None, None],
                [None, None, "d"],
            ]
        )
        pdt.assert_frame_equal(df, expected, check_dtype=False)
        assert df.iloc[3, 1] == 1  # -- cell values are converted exactly as Pandas does --

    @pytest.mark.parametrize(
        "file_name",
        [
            "2023-half-year-analyses-by-segment.xlsx",
            "emoji.xlsx",
            "more-than-1k-cells.xlsx",
            "stanley-cups.xlsx",
            "vodafone.xlsx",
            "xlsx-subtable-cases.xlsx",
            None,
            "leading-empty-rows",
        ],
    )
    @pytest.mark.parametrize("include_header", [False, True])
    @pytest.mark.parametrize("find_subtable", [True, False])
    def it_partitions_exactly_as_the_stock_reader_does(
        self,
        file_name: str | None,
        include_header: bool,
        find_subtable: bool,
        tmp_path: Path,
        mocker: MockerFixture,
    ):
        if file_name == "leading-empty-rows":
            # -- with a header, the stock reader infers this complete integer column as float --
            cells = {(row, 1): row for row in range(4, 8)}
            cells.update({(row, 2): f"v{row}" for row in range(4, 8)})
            file_path = _write_xlsx(tmp_path, {"Sheet": cells, "Gap": {(1, 1): "a", (5, 1): "b"}})
        elif file_name is None:
            # -- tables separated by long runs of empty rows, and leading empty rows --
            cells: dict[tuple[int, int], Any] = {
                (row + 2, col): f"t{row}-{col}" for row in range(4) for col in range(1, 4)
            }
            cells.update({(50, 2): "Title", (51, 2): 1.5, (51, 3): 2, (52, 2): None})
            cells.update({(row, 1): row for row in range(300, 303)})
            cells[(9_000, 2)] = "far"
            file_path = _write_xlsx(tmp_path, {"Sheet": cells, "Other": {(5, 5): "x"}})
        else:
            file_path = example_doc_path(file_name)

        def partition() -> list[tuple[Any, ...]]:
            return [
                (e.category, e.text, e.metadata.text_as_html, e.metadata.page_name)
                for e in partition_xlsx(
                    file_path, find_subtable=find_subtable, include_header=include_header
                )
            ]

        actual = partition()

        mocker.patch.object(
            _RowCompactingOpenpyxlReader, "get_sheet_data", OpenpyxlReader.get_sheet_data
        )
        assert actual == partition()


class Describe_SubtableParser:
    """Unit-test suite for `unstructured.partition.xlsx._SubtableParser` objects."""

    @pytest.mark.parametrize(
        ("subtable", "expected_value"),
        [
            # -- 1. no leading or trailing single-cell rows --
            (
                pd.DataFrame([["a", "b"], ["c", "d"]], index=[0, 1]),
                pd.DataFrame([["a", "b"], ["c", "d"]], index=[0, 1]),
            ),
            # -- 2. one leading single-cell row --
            (
                pd.DataFrame([["a"], ["b", "c"], ["d", "e"]], index=[0, 1, 2]),
                pd.DataFrame([["b", "c"], ["d", "e"]], index=[1, 2]),
            ),
            # -- 3. two leading single-cell rows --
            (
                pd.DataFrame(
                    [[None, "a"], [None, "b"], ["c", "d"], ["e", "f"]], index=[0, 1, 2, 3]
                ),
                pd.DataFrame([["c", "d"], ["e", "f"]], index=[2, 3]),
            ),
            # -- 4. one trailing single-cell row --
            (
                pd.DataFrame([["a", "b"], ["c", "d"], [None, "e"]], index=[0, 1, 2]),
                pd.DataFrame([["a", "b"], ["c", "d"]], index=[0, 1]),
            ),
            # -- 5. two trailing single-cell rows --
            (
                pd.DataFrame([["a", "b"], ["c", "d"], ["e"], ["f"]], index=[0, 1, 2, 3]),
                pd.DataFrame([["a", "b"], ["c", "d"]], index=[0, 1]),
            ),
            # -- 6. one leading, one trailing single-cell rows --
            (
                pd.DataFrame([["a"], ["b", "c"], ["d", "e"], [None, "f"]], index=[0, 1, 2, 3]),
                pd.DataFrame([["b", "c"], ["d", "e"]], index=[1, 2]),
            ),
            # -- 7. two leading, one trailing single-cell rows --
            (
                pd.DataFrame([["a"], ["b"], ["c", "d"], ["e", "f"], ["g"]], index=[0, 1, 2, 3, 4]),
                pd.DataFrame([["c", "d"], ["e", "f"]], index=[2, 3]),
            ),
            # -- 8. one leading, two trailing single-cell rows --
            (
                pd.DataFrame(
                    [[None, "a"], ["b", "c"], ["d", "e"], [None, "f"], [None, "g"]],
                    index=[0, 1, 2, 3, 4],
                ),
                pd.DataFrame([["b", "c"], ["d", "e"]], index=[1, 2]),
            ),
            # -- 9. two leading, two trailing single-cell rows --
            (
                pd.DataFrame(
                    [["a"], ["b"], ["c", "d"], ["e", "f"], ["g"], ["h"]], index=[0, 1, 2, 3, 4, 5]
                ),
                pd.DataFrame([["c", "d"], ["e", "f"]], index=[2, 3]),
            ),
            # -- 10. single-row core-table, no leading or trailing single-cell rows --
            (
                pd.DataFrame([["a", "b", "c"]], index=[0]),
                pd.DataFrame([["a", "b", "c"]], index=[0]),
            ),
            # -- 11. single-row core-table, one leading single-cell row --
            (
                pd.DataFrame([["a"], ["b", "c", "d"]], index=[0, 1]),
                pd.DataFrame([["b", "c", "d"]], index=[1]),
            ),
            # -- 12. single-row core-table, two trailing single-cell rows --
            (
                pd.DataFrame([["a", "b", "c"], ["d"], ["e"]], index=[0, 1, 2]),
                pd.DataFrame([["a", "b", "c"]], index=[0]),
            ),
        ],
    )
    def it_extracts_the_core_table_from_a_subtable(
        self, subtable: pd.DataFrame, expected_value: pd.DataFrame
    ):
        """core-table is correctly distinguished from leading and trailing single-cell rows."""
        subtable_parser = _SubtableParser(subtable)

        core_table = subtable_parser.core_table

        assert core_table is not None
        pdt.assert_frame_equal(core_table, expected_value)

    @pytest.mark.parametrize(
        ("subtable", "expected_value"),
        [
            (pd.DataFrame([["a", "b"], ["c", "d"]]), []),
            (pd.DataFrame([["a"], ["b", "c"], ["d", "e"]]), ["a"]),
            (pd.DataFrame([[None, "a"], [None, "b"], ["c", "d"], ["e", "f"]]), ["a", "b"]),
            (pd.DataFrame([["a", "b"], ["c", "d"], [None, "e"]]), []),
            (pd.DataFrame([["a", "b"], ["c", "d"], ["e"], ["f"]]), []),
            (pd.DataFrame([["a"], ["b", "c"], ["d", "e"], [None, "f"]]), ["a"]),
            (pd.DataFrame([["a"], ["b"], ["c", "d"], ["e", "f"], ["g"]]), ["a", "b"]),
            (pd.DataFrame([[None, "a"], ["b", "c"], ["d", "e"], [None, "f"], [None, "g"]]), ["a"]),
            (pd.DataFrame([["a"], ["b"], ["c", "d"], ["e", "f"], ["g"], ["h"]]), ["a", "b"]),
            (pd.DataFrame([["a", "b", "c"]]), []),
            (pd.DataFrame([["a"], ["b", "c", "d"]]), ["a"]),
            (pd.DataFrame([["a", "b", "c"], ["d"], ["e"]]), []),
        ],
    )
    def it_extracts_the_leading_single_cell_rows_from_a_subtable(
        self, subtable: pd.DataFrame, expected_value: pd.DataFrame
    ):
        subtable_parser = _SubtableParser(subtable)
        leading_single_cell_row_texts = list(subtable_parser.iter_leading_single_cell_rows_texts())
        assert leading_single_cell_row_texts == expected_value

    @pytest.mark.parametrize(
        ("subtable", "expected_value"),
        [
            (pd.DataFrame([["a", "b"], ["c", "d"]]), []),
            (pd.DataFrame([["a"], ["b", "c"], ["d", "e"]]), []),
            (pd.DataFrame([[None, "a"], [None, "b"], ["c", "d"], ["e", "f"]]), []),
            (pd.DataFrame([["a", "b"], ["c", "d"], [None, "e"]]), ["e"]),
            (pd.DataFrame([["a", "b"], ["c", "d"], ["e"], ["f"]]), ["e", "f"]),
            (pd.DataFrame([["a"], ["b", "c"], ["d", "e"], [None, "f"]]), ["f"]),
            (pd.DataFrame([["a"], ["b"], ["c", "d"], ["e", "f"], ["g"]]), ["g"]),
            (
                pd.DataFrame([[None, "a"], ["b", "c"], ["d", "e"], [None, "f"], [None, "g"]]),
                ["f", "g"],
            ),
            (pd.DataFrame([["a"], ["b"], ["c", "d"], ["e", "f"], ["g"], ["h"]]), ["g", "h"]),
            (pd.DataFrame([["a", "b", "c"]]), []),
            (pd.DataFrame([["a"], ["b", "c", "d"]]), []),
            (pd.DataFrame([["a", "b", "c"], ["d"], ["e"]]), ["d", "e"]),
        ],
    )
    def it_extracts_the_trailing_single_cell_rows_from_a_subtable(
        self, subtable: pd.DataFrame, expected_value: pd.DataFrame
    ):
        subtable_parser = _SubtableParser(subtable)

        trailing_single_cell_row_texts = list(
            subtable_parser.iter_trailing_single_cell_rows_texts()
        )

        assert trailing_single_cell_row_texts == expected_value


def _legacy_xlsx_components(worksheet_df):
    """Original dense graph implementation, retained only as a compatibility oracle."""
    rows, cols = worksheet_df.shape
    graph = nx.grid_2d_graph(rows, cols)
    graph.remove_nodes_from(
        (row, col)
        for row in range(rows)
        for col in range(cols)
        if pd.isna(worksheet_df.iloc[row, col])
    )
    return list(
        _ConnectedComponents(worksheet_df)._merge_overlapping_tables(
            [_ConnectedComponent(worksheet_df, cells) for cells in nx.connected_components(graph)]
        )
    )


def test_sparse_xlsx_matches_legacy_for_every_three_by_three_occupancy():
    # Exhaustive shapes cover diagonal separation, holes, bridges, and row-overlap merging.
    for bits in range(1 << 9):
        frame = pd.DataFrame(
            [
                ["value" if bits & (1 << (row * 3 + col)) else None for col in range(3)]
                for row in range(3)
            ]
        )
        actual = list(_ConnectedComponents(frame))
        expected = _legacy_xlsx_components(frame)
        assert [c._cell_coordinate_set for c in actual] == [
            c._cell_coordinate_set for c in expected
        ], bits


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("infer_table_structure", [False, True])
def test_sparse_xlsx_serialized_output_matches_legacy(
    tmp_path, monkeypatch, include_header, infer_table_structure
):
    rng = np.random.default_rng(4357)
    path = tmp_path / "compatibility.xlsx"
    with pd.ExcelWriter(path) as writer:
        for index, density in enumerate([0.0, 0.05, 0.3, 0.7, 1.0]):
            values = rng.choice([None, "", "text", 0, False, 3.5], size=(12, 9))
            values[rng.random((12, 9)) > density] = None
            pd.DataFrame(values).to_excel(
                writer, sheet_name=f"case{index}", index=False, header=False
            )
    kwargs = {"include_header": include_header, "infer_table_structure": infer_table_structure}
    actual = [element.to_dict() for element in partition_xlsx(str(path), **kwargs)]
    monkeypatch.setattr(
        _ConnectedComponents,
        "_connected_components",
        property(lambda self: _legacy_xlsx_components(self._worksheet_df)),
    )
    expected = [element.to_dict() for element in partition_xlsx(str(path), **kwargs)]
    assert actual == expected


@pytest.mark.parametrize(
    "filename",
    [
        "stanley-cups.xlsx",
        "emoji.xlsx",
        "empty.xlsx",
        "more-than-1k-cells.xlsx",
        "xlsx-subtable-cases.xlsx",
        "language-docs/eng_spa.xlsx",
    ],
)
def test_sparse_xlsx_existing_workbook_output_matches_legacy(filename, monkeypatch):
    path = str(Path("example-docs") / filename)
    actual = [element.to_dict() for element in partition_xlsx(path)]
    monkeypatch.setattr(
        _ConnectedComponents,
        "_connected_components",
        property(lambda self: _legacy_xlsx_components(self._worksheet_df)),
    )
    expected = [element.to_dict() for element in partition_xlsx(path)]
    assert actual == expected


def test_partition_xlsx_does_not_link_an_element_to_a_title_on_another_worksheet(tmp_path: Path):
    file_path = _write_xlsx(
        tmp_path,
        {
            "Sales": {
                (1, 1): "Sales 2025",
                (3, 1): "Region",
                (3, 2): "Euro",
                (4, 1): "North",
                (4, 2): 10,
                (6, 1): "Notes on sales",
            },
            "Staff": {(1, 1): "Name", (1, 2): "Role", (2, 1): "Ann", (2, 2): "Engineer"},
        },
    )

    sales_title, sales_table, notes_title, staff_table = partition_xlsx(file_path)

    assert isinstance(sales_title, Title)
    assert isinstance(notes_title, Title)
    assert isinstance(staff_table, Table)
    assert sales_table.metadata.parent_id == sales_title.id
    assert staff_table.metadata.page_name == "Staff"
    assert staff_table.metadata.parent_id is None


def _write_date_cells(tmp_path: Path, rows: list[list[Any]], number_format: str | None) -> str:
    """Write `rows` to the only worksheet, with `number_format` on each date when it is given."""
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    assert worksheet is not None
    for row in rows:
        worksheet.append(row)
    for cell in (c for row in worksheet.iter_rows() for c in row if c.is_date and number_format):
        cell.number_format = number_format  # pyright: ignore
    file_path = str(tmp_path / "dates.xlsx")
    workbook.save(file_path)
    return file_path


@pytest.mark.parametrize("find_subtable", [True, False])
@pytest.mark.parametrize(
    "number_format",
    [
        None,
        "mm-dd-yy",
        "DD/MM/YYYY",
        "[$-409]d-mmm-yy;@",
        "[$-F800]dddd, mmmm dd, yyyy",
        'd "hs" m',
    ],
)
def test_partition_xlsx_writes_a_date_without_a_time(
    tmp_path: Path, number_format: str | None, find_subtable: bool
):
    rows = [["Date", "Paid"], [date(2026, 1, 2), 5], [None, 6], [date(2026, 1, 3), 7]]
    file_path = _write_date_cells(tmp_path, rows, number_format)

    (table,) = partition_xlsx(file_path, find_subtable=find_subtable)

    assert table.text == "Date Paid\n\n2026-01-02 5\n\n6\n\n2026-01-03 7"
    assert table.metadata.text_as_html == (
        "<table><tr><td>Date</td><td>Paid</td></tr><tr><td>2026-01-02</td><td>5</td></tr>"
        "<tr><td/><td>6</td></tr><tr><td>2026-01-03</td><td>7</td></tr></table>"
    )


def test_partition_xlsx_writes_a_date_outside_a_table_without_a_time(tmp_path: Path):
    file_path = _write_date_cells(tmp_path, [["Report"], [date(2026, 1, 2)]], None)

    assert [e.text for e in partition_xlsx(file_path)] == ["Report", "2026-01-02"]


@pytest.mark.parametrize(
    ("value", "number_format"),
    [
        (datetime(2026, 1, 2), "yyyy-mm-dd hh:mm"),
        (datetime(2026, 1, 2), 'yyyy-mm-dd "at" h AM/PM'),
        # -- the value picks the section, and the one for this date shows a time --
        (datetime(2026, 1, 2), "[<1]yyyy-mm-dd;yyyy-mm-dd hh:mm"),
        # -- a time the format hides is still in the file --
        (datetime(2026, 1, 2, 15, 30), "yyyy-mm-dd"),
    ],
)
def test_partition_xlsx_keeps_the_time_of_a_point_in_time(
    tmp_path: Path, value: datetime, number_format: str
):
    file_path = _write_date_cells(tmp_path, [["When", "Paid"], [value, 5]], number_format)

    (table,) = partition_xlsx(file_path)

    assert table.text == f"When Paid\n\n{value:%Y-%m-%d %H:%M:%S} 5"


def test_partition_xlsx_does_not_parse_a_number_format_longer_than_excel_allows(tmp_path: Path):
    # -- matching the unclosed brackets of such a format takes quadratic time --
    rows = [["Date", "Paid"], *([date(2026, 1, day), day] for day in range(1, 4))]
    file_path = _write_date_cells(tmp_path, rows, "d" + "[" * 10_000)

    (table,) = partition_xlsx(file_path)

    assert table.text == (
        "Date Paid\n\n2026-01-01 00:00:00 1\n\n2026-01-02 00:00:00 2\n\n2026-01-03 00:00:00 3"
    )


def test_partition_xlsx_reads_a_date_whose_style_is_not_in_the_workbook(tmp_path: Path):
    file_path = _write_date_cells(tmp_path, [["Date", "Paid"], [date(2026, 1, 2), 5]], None)
    broken_file_path = str(tmp_path / "broken.xlsx")
    with ZipFile(file_path) as source, ZipFile(broken_file_path, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content, count = re.subn(
                    rb'<c r="A2"[^>]*>.*?</c>',
                    b'<c r="A2" s="99" t="d"><v>2026-01-02T00:00:00</v></c>',
                    content,
                )
                assert count == 1
            target.writestr(name, content)

    (table,) = partition_xlsx(broken_file_path)

    assert table.text == "Date Paid\n\n2026-01-02 00:00:00 5"


def test_partition_xlsx_parses_each_number_format_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    parsed: list[str] = []
    is_date_only_format = xlsx_module._is_date_only_format

    def spy(number_format: str) -> bool:
        parsed.append(number_format)
        return is_date_only_format(number_format)

    monkeypatch.setattr(xlsx_module, "_is_date_only_format", spy)
    rows = [["Date", "Paid"], *([date(2026, 1, day), day] for day in range(1, 4))]
    file_path = _write_date_cells(tmp_path, rows, "dd/mm/yyyy")

    (table,) = partition_xlsx(file_path)

    assert table.text == "Date Paid\n\n2026-01-01 1\n\n2026-01-02 2\n\n2026-01-03 3"
    assert parsed == ["dd/mm/yyyy"]


# ------------------------------------------------------------------------------------------------
# MODULE-LEVEL FIXTURES
# ------------------------------------------------------------------------------------------------


def _write_xlsx(tmp_path: Path, sheets: dict[str, dict[tuple[int, int], Any]]) -> str:
    """Write an XLSX file with the `{(row, col): value}` cells (1-based) of each named worksheet."""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)  # pyright: ignore[reportArgumentType]
    for sheet_name, cells in sheets.items():
        worksheet = workbook.create_sheet(sheet_name)
        for (row, col), value in cells.items():
            worksheet.cell(row, col, value)
    file_path = str(tmp_path / "workbook.xlsx")
    workbook.save(file_path)
    return file_path


def _replace_in_styles(file_path: str, element: str, replacement: str) -> io.BytesIO:
    """The workbook at `file_path` with `replacement` instead of `element` in its stylesheet."""
    return _replace_in_part(
        file_path, "xl/styles.xml", rf"<{element}\b.*?</{element}>", replacement
    )


def _replace_in_part(file_path: str, part: str, pattern: str, replacement: str) -> io.BytesIO:
    """The workbook at `file_path` with the match of `pattern` in `part` replaced."""
    file = io.BytesIO()
    with ZipFile(file_path) as source, ZipFile(file, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == part:
                xml, count = re.subn(pattern, replacement, content.decode(), flags=re.DOTALL)
                assert count == 1
                content = xml.encode()
            target.writestr(name, content)
    file.seek(0)
    return file
