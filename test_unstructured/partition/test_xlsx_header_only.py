"""Public API coverage for worksheets whose only content is their header row."""

import io

import openpyxl
import pytest

from unstructured.documents.elements import Table
from unstructured.partition.xlsx import partition_xlsx


def _workbook_bytes(rows):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "Template"
    for row in rows:
        worksheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


@pytest.mark.parametrize("headers", [["Name", "Age"], ["Heading"], ["नाम", "单价", "<value>"]])
@pytest.mark.parametrize("infer_table_structure", [False, True])
@pytest.mark.parametrize("find_subtable", [False, True])
@pytest.mark.parametrize("input_type", ["filename", "file"])
def test_header_only_worksheet_keeps_its_requested_headers(
    headers, infer_table_structure, find_subtable, input_type, tmp_path
):
    payload = _workbook_bytes([headers])
    if input_type == "filename":
        path = tmp_path / "template.xlsx"
        path.write_bytes(payload)
        source = {"filename": str(path)}
    else:
        source = {"file": io.BytesIO(payload)}

    elements = partition_xlsx(
        **source,
        include_header=True,
        find_subtable=find_subtable,
        infer_table_structure=infer_table_structure,
        starting_page_number=7,
    )

    assert len(elements) == 1
    table = elements[0]
    assert isinstance(table, Table)
    assert table.text == " ".join(headers)
    assert table.metadata.page_name == "Template"
    assert table.metadata.page_number == 7
    if infer_table_structure:
        from lxml import html

        document = html.fromstring(table.metadata.text_as_html)
        assert document.xpath("//tr/*/text()") == headers
    else:
        assert table.metadata.text_as_html is None


@pytest.mark.parametrize("include_header", [False, True])
def test_truly_empty_worksheet_still_has_no_elements(include_header):
    assert partition_xlsx(file=io.BytesIO(_workbook_bytes([])), include_header=include_header) == []


def test_header_and_data_rows_remain_a_single_table():
    elements = partition_xlsx(
        file=io.BytesIO(_workbook_bytes([["Name", "Age"], ["Alice", 30]])), include_header=True
    )

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "Name Age\n\nAlice 30"


def test_a_single_content_row_without_header_mode_is_retained():
    elements = partition_xlsx(
        file=io.BytesIO(_workbook_bytes([["Name", "Age"]])), include_header=False
    )

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "Name Age"


@pytest.mark.parametrize("headings", [[None, "Report"], [None, None, "Report"]])
def test_crop_blank_leading_header_columns(headings):
    elements = partition_xlsx(
        file=io.BytesIO(_workbook_bytes([headings])), include_header=True, find_subtable=True
    )
    assert [e.text for e in elements] == ["Report"]
    assert "Unnamed:" not in elements[0].metadata.text_as_html


def test_skip_whitespace_only_header():
    assert not partition_xlsx(
        file=io.BytesIO(_workbook_bytes([[" "]])), include_header=True, find_subtable=True
    )


@pytest.mark.parametrize("headings", [["#N/A"], ["#REF!"], [" ", None, " "]])
def test_missing_header_values_do_not_create_a_table(headings):
    assert (
        partition_xlsx(
            file=io.BytesIO(_workbook_bytes([headings])), include_header=True, find_subtable=True
        )
        == []
    )


@pytest.mark.parametrize("header", ["Employee", 0, "员工"])
@pytest.mark.parametrize("infer_table_structure", [True, False])
@pytest.mark.parametrize("offset", [0, 1, 2])
def test_single_column_header_precedes_all_data_rows(header, infer_table_structure, offset):
    """Keep the requested heading once, even across separate groups of cells."""
    rows = [[None] * offset + [value] for value in (header, "Alice", None, "Bob")]
    elements = partition_xlsx(
        file=io.BytesIO(_workbook_bytes(rows)),
        include_header=True,
        infer_table_structure=infer_table_structure,
        starting_page_number=7,
    )

    assert [e.text for e in elements] == [str(header), "Alice", "Bob"]
    assert elements[0].metadata.page_name == "Template"
    assert elements[0].metadata.page_number == 7


@pytest.mark.parametrize("header", [None, " ", "#REF!"])
@pytest.mark.parametrize("offset", [0, 1])
def test_single_column_missing_header_does_not_add_text(header, offset):
    """Do not expose generated column names or missing values as headings."""
    rows = [[None] * offset + [value] for value in (header, "Alice")]
    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [e.text for e in elements] == ["Alice"]


def test_unnamed_column_with_data_is_not_a_blank_leading_column():
    """Do not repeat a heading already rendered in a multi-column table."""
    rows = [[None, "Employee"], [1, "Alice"], [2, "Bob"]]
    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert elements[0].text == "Unnamed: 0 Employee\n\n1 Alice\n\n2 Bob"


@pytest.mark.parametrize("infer_table_structure", [False, True])
def test_requested_headers_include_columns_with_no_data(infer_table_structure: bool) -> None:
    """A named column belongs to the table even if nobody has filled it in yet."""
    rows = [["Order", "Total", "Paid", "Balance"], [104, 500], [105, 200]]
    (table,) = partition_xlsx(
        file=io.BytesIO(_workbook_bytes(rows)),
        include_header=True,
        infer_table_structure=infer_table_structure,
    )

    assert table.text == "Order Total Paid Balance\n\n104 500\n\n105 200"
    if infer_table_structure:
        assert table.metadata.text_as_html == (
            "<table><tr><td>Order</td><td>Total</td><td>Paid</td><td>Balance</td></tr>"
            "<tr><td>104</td><td>500</td><td/><td/></tr>"
            "<tr><td>105</td><td>200</td><td/><td/></tr></table>"
        )
    else:
        assert table.metadata.text_as_html is None


def test_empty_leading_column_keeps_its_heading_only_on_the_first_table() -> None:
    """Do not extend a later table or cross a blank column to pick up another label."""
    rows = [
        [None, "Notes", "Item", "Qty", None, "Other"],
        [None, None, "Coffee", 2],
        [],
        [None, None, "Tea", 3],
    ]

    first, second = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert first.text == "Notes Item Qty\n\nCoffee 2"
    assert first.metadata.text_as_html is not None
    assert "<tr><td/><td>Coffee</td><td>2</td></tr>" in first.metadata.text_as_html
    assert "Notes" not in second.text


def test_requested_headers_precede_a_list_in_a_partially_filled_table() -> None:
    """Keep the headings even when the data rows are all emitted as individual elements."""
    rows = [["ID", "Seat"], [103], [105]]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == ["ID Seat", "103", "105"]
    assert elements[0].metadata.text_as_html == "<table><tr><td>ID</td><td>Seat</td></tr></table>"


def test_no_heading_table_when_a_later_table_has_the_headings() -> None:
    """A note below the headings must not repeat them, because the table shows all of them."""
    rows = [["Product", "Price", "Stock"], ["Prices in EUR"], [], ["Apple", 1, 10], ["Pear", 2, 5]]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == [
        "Prices in EUR",
        "Product Price Stock\n\nApple 1 10\n\nPear 2 5",
    ]


def test_heading_table_when_only_one_of_two_equal_headings_has_data() -> None:
    """Compare the columns by position, so that the empty second "Price" isn't lost."""
    rows = [["Product", "Price", "Price"], ["Prices in EUR"], [], ["Apple", 1], ["Pear", 2]]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == [
        "Product Price Price",
        "Prices in EUR",
        "Product Price\n\nApple 1\n\nPear 2",
    ]


def test_no_heading_table_when_a_later_table_spans_the_empty_column() -> None:
    """The later table already shows a heading whose column is empty but lies inside it."""
    rows = [
        ["Product", "Price", "Discount", "Stock"],
        ["Prices in EUR"],
        [],
        ["Apple", 1, None, 10],
        ["Pear", 2, None, 5],
    ]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == [
        "Prices in EUR",
        "Product Price Discount Stock\n\nApple 1 10\n\nPear 2 5",
    ]


def test_heading_table_when_the_values_of_a_column_are_only_emitted_as_text() -> None:
    """A single cell further down is emitted as text, so it doesn't show its heading."""
    rows = [["ID", "Seat"], [103], [], [None, "12A"]]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == ["ID Seat", "103", "12A"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            [["Sales report"], [], [None, "Region", "Euro"], [None, "North", 10]],
            ["Sales report", "Unnamed: 1 Unnamed: 2\n\nRegion Euro\n\nNorth 10"],
        ),
        ([["Sales report"], [None, "North"], [None, "South"]], ["Sales report", "North", "South"]),
        ([[None, None, "Team"], ["Ann"], ["Bob"]], ["Team", "Ann", "Bob"]),
        ([["Name", None, "Comment"], ["Ann"], ["Bob"]], ["Name", "Comment", "Ann", "Bob"]),
    ],
    ids=["title-left-of-table", "title-left-of-list", "title-right-of-list", "separate-headings"],
)
def test_first_row_is_kept_when_no_table_shows_it(rows: list, expected: list[str]) -> None:
    """The first row is only in the column labels, so it is lost if no element renders them."""
    elements = partition_xlsx(
        file=io.BytesIO(_workbook_bytes(rows)), include_header=True, starting_page_number=7
    )

    assert [element.text for element in elements] == expected
    assert {element.metadata.page_name for element in elements} == {"Template"}
    assert {element.metadata.page_number for element in elements} == {7}


def test_first_row_is_not_repeated_when_a_later_table_shows_it() -> None:
    rows = [["Item", "Qty"], [None, None, "A note"], [], ["Tea", 3], ["Coffee", 2]]

    elements = partition_xlsx(file=io.BytesIO(_workbook_bytes(rows)), include_header=True)

    assert [element.text for element in elements] == ["A note", "Item Qty\n\nTea 3\n\nCoffee 2"]
