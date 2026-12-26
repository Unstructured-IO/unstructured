import pytest

from unstructured.partition.pdf_image.table_text import table_text_in_row_order


def _html(*rows: str) -> str:
    """A table with one row per string, whose cells are separated by "|"."""
    trs = ("".join(f"<td>{cell}</td>" for cell in row.split("|")) for row in rows)
    return f"<table>{''.join(f'<tr>{tr}</tr>' for tr in trs)}</table>"


TABLE_HTML = _html("Item|2022|2021", "Revenue|100|90", "Costs|40|35")


def test_column_ordered_text_is_read_by_rows():
    text = "Item  Revenue  Costs  2022  100  40  2021  90  35 "

    assert table_text_in_row_order(text, TABLE_HTML) == "Item 2022 2021 Revenue 100 90 Costs 40 35"


def test_text_with_line_breaks_gets_one_line_per_row():
    text = "Item\nRevenue\nCosts\n2022\n100\n40\n2021\n90\n35\n"

    assert (
        table_text_in_row_order(text, TABLE_HTML) == "Item 2022 2021\nRevenue 100 90\nCosts 40 35"
    )


@pytest.mark.parametrize(
    ("text", "html", "expected"),
    [
        pytest.param(
            "Item REVENUE Costs 2022 1,100 40 2021 90 35",
            _html("ltem.|Item|2022|2021", "Revenue:|1.100|90", "Costs|40|35|~"),
            "Item 2022 2021 REVENUE 1,100 90 Costs 40 35",
            id="ocr-case-punctuation-and-extra-words",
        ),
        pytest.param(
            "Item Revenue Costs 2022 100 -40 2021 90 (35)",
            TABLE_HTML,
            "Item 2022 2021 Revenue 100 90 Costs -40 (35)",
            id="signs-lost-in-cells",
        ),
        pytest.param(
            "Item Revenue Costs 2022 40 -40 2021 (35) 35",
            _html("Item|2022|2021", "Revenue|40|(35)", "Costs|-40|35"),
            "Item 2022 2021 Revenue 40 (35) Costs -40 35",
            id="same-amounts-with-and-without-sign",
        ),
        pytest.param(
            "Item Revenue Costs 2022 $ 100 ( 40 ) 2021 $ 90 - 35",
            _html("Item|2022|2021", "Revenue|$ 100|$ 90", "Costs|( 40 )|- 35"),
            "Item 2022 2021 Revenue $ 100 $ 90 Costs ( 40 ) - 35",
            id="standalone-signs",
        ),
        pytest.param(
            "Item R & D Tax ( net ) 2022 100 40",
            _html("Item|2022", "R & D|100", "Tax ( net )|40"),
            "Item 2022 R & D 100 Tax ( net ) 40",
            id="standalone-marks-inside-a-label",
        ),
    ],
)
def test_reordered_text_keeps_its_own_spelling(text, html, expected):
    assert table_text_in_row_order(text, html) == expected
    assert sorted(expected.split()) == sorted(text.split())


@pytest.mark.parametrize(
    ("text", "html"),
    [
        pytest.param(
            "Item Price Tea 5 Coffee 6",
            _html("Item|Price", "Tea|5", "Coffee|6", "Tea|5", "Coffee|6"),
            id="cells-repeat-rows",
        ),
        pytest.param(
            "Item Revenue Costs 2022 100 40 2021 90 35",
            _html("Item|2022|2021", "Revenue|100|90", "Costs|40"),
            id="cells-miss-a-word",
        ),
        pytest.param(
            "Item Revenue Costs 2022 559 40 2021 90 35",
            _html("Item|2022|2021", "Revenue|599|90", "Costs|40|35"),
            id="cells-misread-a-number",
        ),
        pytest.param(
            "Item Revenue Costs 2022 40 -40 2021 90 35",
            _html("Item|2022|2021", "Revenue|40|90", "Costs|40|35"),
            id="cells-lose-one-of-two-signs",
        ),
        pytest.param(
            "Item Revenue Costs 2022 100 - 40 2021 90 35",
            _html("Item|2022|2021", "Revenue|100|90", "Costs|40|- 35"),
            id="standalone-minus-would-move-to-another-number",
        ),
        pytest.param(
            "Item Revenue Costs 2022 100 ( 40 ) 2021 90 35",
            _html("Item|2022|2021", "Revenue|100|90", "Costs|40|( 35 )"),
            id="standalone-parentheses-would-move-to-another-number",
        ),
        pytest.param(
            "Item Revenue * Costs Status Open Closed",
            _html("Item|Status", "Revenue|Open", "Costs *|Closed"),
            id="standalone-mark-would-move-to-another-word",
        ),
        pytest.param(
            "Item Costs * 2022 40",
            _html("Item *|2022", "Costs|40"),
            id="standalone-mark-beside-a-number-would-move-to-another-word",
        ),
        pytest.param(
            "Item Tax ( net ) Fees Status Open Closed",
            _html("Item|Status", "Tax net|Open", "( Fees )|Closed"),
            id="standalone-parentheses-would-move-to-another-word",
        ),
        pytest.param("Item  2022\nRevenue  100", _html("Item|2022", "Revenue|100"), id="in-order"),
        pytest.param("Item Revenue 2022 100", "<div>Item 2022 Revenue 100</div>", id="no-table"),
        pytest.param("Item Revenue 2022 100", "", id="empty-html"),
        pytest.param(" ", TABLE_HTML, id="no-words"),
    ],
)
def test_text_is_kept_when_reordering_is_not_certain_to_be_safe(text, html):
    assert table_text_in_row_order(text, html) == text
