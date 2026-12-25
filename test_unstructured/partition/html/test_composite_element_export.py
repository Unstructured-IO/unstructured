"""HTML exports keep all the text of a chunk that has a table in it."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup, Tag

from unstructured.chunking.basic import chunk_elements
from unstructured.documents.elements import (
    CompositeElement,
    Element,
    ElementMetadata,
    NarrativeText,
    Table,
)
from unstructured.partition.html.convert import elements_to_html

INTRO = NarrativeText("Prices for <March> & April.")
OUTRO = NarrativeText("Prices include tax.")


def _table(*rows: tuple[str, ...]) -> Table:
    html = "".join(f"<tr>{''.join(f'<td>{cell}</td>' for cell in row)}</tr>" for row in rows)
    return Table(
        " ".join(cell for row in rows for cell in row),
        metadata=ElementMetadata(text_as_html=f"<table>{html}</table>"),
    )


PRICES = _table(("Item", "Price"), ("Apple", "5"))
STOCK = _table(("Item", "Stock"), ("Apple", "40"))


def _exported(chunk: Element) -> list[tuple[str, str]]:
    """Tag name and text of each block in the HTML for `chunk`."""
    soup = BeautifulSoup(elements_to_html([chunk], no_group_by_page=True), "html.parser")
    (root,) = soup.find_all(id=chunk.id)
    assert root["class"] == ["CompositeElement"]
    blocks = [root] if root.name != "div" else [c for c in root.children if isinstance(c, Tag)]
    return [(block.name, block.get_text(" ", strip=True)) for block in blocks]


@pytest.mark.parametrize("include_orig_elements", [True, False])
@pytest.mark.parametrize(
    "elements",
    [
        [INTRO, PRICES, OUTRO],
        [INTRO, PRICES],
        [PRICES, OUTRO],
        [INTRO, PRICES, STOCK, OUTRO],
        [PRICES, INTRO, OUTRO, STOCK],
    ],
)
def test_chunk_with_a_table_keeps_its_other_text_in_order(
    elements: list[Element], include_orig_elements: bool
):
    (chunk,) = chunk_elements(
        elements, isolate_table=False, include_orig_elements=include_orig_elements
    )
    assert isinstance(chunk, CompositeElement)

    assert _exported(chunk) == [
        ("table" if isinstance(e, Table) else "p", " ".join(e.text.split())) for e in elements
    ]


def test_a_table_is_not_mistaken_for_the_same_words_in_a_sentence():
    chunk = CompositeElement(
        "We have 5 items.\n\n5",
        metadata=ElementMetadata(text_as_html="<table><tr><td>5</td></tr></table>"),
    )

    assert _exported(chunk) == [("p", "We have 5 items."), ("table", "5")]


def test_text_is_kept_when_the_table_html_has_other_text():
    """Text read from a table image can differ from the text in its HTML."""
    chunk = CompositeElement(
        "Before.\n\nltem 5\n\nAfter.",
        metadata=ElementMetadata(text_as_html="<table><tr><td>Item</td><td>5</td></tr></table>"),
    )

    assert _exported(chunk) == [
        ("table", "Item 5"),
        ("p", "Before."),
        ("p", "ltem 5"),
        ("p", "After."),
    ]


def test_chunk_that_is_only_a_table_exports_as_that_table():
    chunk = CompositeElement(PRICES.text, metadata=PRICES.metadata)

    assert _exported(chunk) == [("table", "Item Price Apple 5")]


def test_chunk_without_html_exports_its_text():
    chunk = CompositeElement("First.\n\nSecond.")

    html = elements_to_html([chunk], no_group_by_page=True)

    root = BeautifulSoup(html, "html.parser").find(id=chunk.id)
    assert root.name == "div"
    assert root.get_text(strip=True) == "First.\n\nSecond."
