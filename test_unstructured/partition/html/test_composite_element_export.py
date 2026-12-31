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
from unstructured.partition.html import partition_html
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


INLINE_HTML = "<p>Text from element 1</p><a>Text from element 2</a>"
INLINE_TEXT = "Text from element 1 Text from element 2"


def test_consecutive_tags_that_make_up_one_paragraph_are_exported_once():
    """The v2 HTML parser merges inline elements into one element with several tags."""
    chunk = CompositeElement(
        f"Before.\n\n{INLINE_TEXT}\n\nAfter.", metadata=ElementMetadata(text_as_html=INLINE_HTML)
    )

    assert _exported(chunk) == [
        ("p", "Before."),
        ("p", "Text from element 1"),
        ("a", "Text from element 2"),
        ("p", "After."),
    ]


def test_several_merged_elements_and_a_table_are_each_exported_once_in_order():
    elements = [
        NarrativeText(INLINE_TEXT, metadata=ElementMetadata(text_as_html=INLINE_HTML)),
        INTRO,
        PRICES,
        NarrativeText(
            "See the terms here",
            metadata=ElementMetadata(text_as_html="<b>See</b><i>the terms here</i>"),
        ),
    ]
    (chunk,) = chunk_elements(elements, isolate_table=False)

    assert _exported(chunk) == [
        ("p", "Text from element 1"),
        ("a", "Text from element 2"),
        ("p", INTRO.text),
        ("table", "Item Price Apple 5"),
        ("b", "See"),
        ("i", "the terms here"),
    ]


def test_tags_that_only_start_like_a_paragraph_do_not_swallow_it():
    chunk = CompositeElement(
        "One two three", metadata=ElementMetadata(text_as_html="<b>One</b><i>two</i><u>four</u>")
    )

    assert _exported(chunk) == [("b", "One"), ("i", "two"), ("u", "four"), ("p", "One two three")]


def _body_text(chunk: Element) -> str:
    html = elements_to_html([chunk], no_group_by_page=True)
    return " ".join(BeautifulSoup(html, "html.parser").body.get_text(" ").split())


@pytest.mark.parametrize("overlap", [0, 20])
def test_chunks_of_an_oversized_element_export_only_their_own_text(overlap: int):
    words = " ".join(f"word{i}" for i in range(60))
    element = NarrativeText(words, metadata=ElementMetadata(text_as_html=f"<p>{words}</p>"))
    chunks = chunk_elements(
        [INTRO, element], max_characters=100, overlap=overlap, overlap_all=bool(overlap)
    )
    assert len(chunks) > 2

    for chunk in chunks:
        assert _body_text(chunk) == " ".join(chunk.text.split())


def test_first_chunk_without_orig_elements_keeps_the_html_of_the_element():
    """Nothing shows that this chunk was split, so its HTML is kept, but not repeated as text."""
    words = " ".join(f"word{i}" for i in range(60))
    element = NarrativeText(words, metadata=ElementMetadata(text_as_html=f"<p>{words}</p>"))
    first, *others = chunk_elements([element], max_characters=100, include_orig_elements=False)

    assert _exported(first) == [("p", words)]
    for chunk in others:
        assert _body_text(chunk) == chunk.text


def _use_legacy_list_text(elements: list[Element]) -> None:
    """Older saved lists could lose literal markup in text while retaining it in the HTML."""
    (item,) = [e for e in elements if "<command>" in e.text]
    item.text = item.text.replace("<command>", "").rstrip()


@pytest.mark.parametrize("legacy_text", [False, True])
def test_chunk_that_was_not_split_keeps_html_with_more_text_than_the_chunk(legacy_text: bool):
    elements = partition_html(
        text=(
            '<div class="Page"><ul class="UnorderedList">'
            '<li class="ListItem">First item in the list here</li>'
            '<li class="ListItem">Usage: run &lt;command&gt;</li></ul></div>'
        ),
        html_parser_version="v2",
    )
    if legacy_text:
        _use_legacy_list_text(elements)
    chunks = [c for c in chunk_elements(elements) if "Usage" in c.text]
    (chunk,) = chunks
    assert chunk.text.count("<command>") == (0 if legacy_text else 1)

    html = elements_to_html([chunk], no_group_by_page=True)
    items = BeautifulSoup(html, "html.parser").find_all("li")
    assert [" ".join(item.get_text(" ").split()) for item in items] == [
        "First item in the list here",
        "Usage: run <command>",
    ]
    assert _body_text(chunk).count("First item") == 1


@pytest.mark.parametrize("include_orig_elements", [True, False])
@pytest.mark.parametrize(
    ("html", "selector"),
    [
        ('<p>{} <a href="https://example.com/terms">terms</a></p>', "a[href]"),
        ('<figure><img alt="Sales" src="sales.png"/><p>{} terms</p></figure>', "img"),
        ('<p>{} terms<input type="checkbox" checked=""/></p>', "input[checked]"),
        ("<table><tr><td>{}</td><td>terms</td></tr></table>", "table"),
        ('<p>{} <abbr title="Terms of Service">terms</abbr></p>', "abbr[title]"),
        ('<p>{} <time datetime="2026-01-31">terms</time></p>', "time[datetime]"),
        ('<p>{} <span aria-label="Terms of Service">terms</span></p>', "span[aria-label]"),
        ('<p>{} <span id="terms">terms</span></p>', "span#terms"),
    ],
)
def test_content_that_text_cannot_replace_is_exported_once_for_a_split_element(
    html: str, selector: str, include_orig_elements: bool
):
    words = " ".join(f"word{i}" for i in range(60))
    element = NarrativeText(
        f"{words} terms", metadata=ElementMetadata(text_as_html=html.format(words))
    )
    first, *others = chunk_elements(
        [element], max_characters=100, include_orig_elements=include_orig_elements
    )
    assert others

    exported = BeautifulSoup(elements_to_html([first], no_group_by_page=True), "html.parser")
    assert len(exported.select(selector)) == 1
    assert _body_text(first) == element.text
    for chunk in others:
        exported = BeautifulSoup(elements_to_html([chunk], no_group_by_page=True), "html.parser")
        assert exported.select(selector) == []
        assert _body_text(chunk) == chunk.text


def test_an_image_without_text_in_its_html_is_exported_once_for_a_split_element():
    words = " ".join(f"word{i}" for i in range(60))
    html = '<img alt="Sales" src="sales.png"/>'
    element = NarrativeText(words, metadata=ElementMetadata(text_as_html=html))
    chunks = chunk_elements([element], max_characters=100)
    assert len(chunks) > 1

    exported = BeautifulSoup(elements_to_html(chunks, no_group_by_page=True), "html.parser")
    assert len(exported.find_all("img")) == 1
    assert [_body_text(chunk) for chunk in chunks] == [chunk.text for chunk in chunks]


def test_every_link_of_a_split_list_from_the_v2_parser_is_exported_once():
    items = "".join(
        f'<li class="ListItem">Item {i} has a <a href="https://example.com/{i}">link {i}</a></li>'
        for i in range(40)
    )
    elements = partition_html(
        text=f'<div class="Page"><ul class="UnorderedList">{items}</ul></div>',
        html_parser_version="v2",
    )
    chunks = chunk_elements(elements)
    assert sum(bool(c.metadata.is_continuation) for c in chunks) > 0

    exported = BeautifulSoup(elements_to_html(chunks, no_group_by_page=True), "html.parser")
    assert [a["href"] for a in exported.find_all("a")] == [
        f"https://example.com/{i}" for i in range(40)
    ]


def test_the_title_and_datetime_of_a_split_list_from_the_v2_parser_are_exported_once():
    items = "".join(f'<li class="ListItem">Step {i} of the list here</li>' for i in range(40))
    elements = partition_html(
        text=(
            f'<div class="Page"><ul class="UnorderedList">{items}<li class="ListItem">Pay '
            '<abbr title="Value Added Tax">VAT</abbr> by <time datetime="2026-01-31">January</time>'
            "</li></ul></div>"
        ),
        html_parser_version="v2",
    )
    chunks = chunk_elements(elements)
    assert len(chunks) > 1

    exported = BeautifulSoup(elements_to_html(chunks, no_group_by_page=True), "html.parser")
    assert [tag["title"] for tag in exported.select("[title]")] == ["Value Added Tax"]
    assert [tag["datetime"] for tag in exported.select("[datetime]")] == ["2026-01-31"]


@pytest.mark.parametrize("legacy_text", [False, True])
def test_text_that_only_the_html_has_is_exported_for_a_split_element(legacy_text: bool):
    items = "".join(f'<li class="ListItem">Step {i} of the list here</li>' for i in range(40))
    elements = partition_html(
        text=(
            f'<div class="Page"><ul class="UnorderedList">{items}'
            '<li class="ListItem">Usage: run &lt;command&gt;</li></ul></div>'
        ),
        html_parser_version="v2",
    )
    if legacy_text:
        _use_legacy_list_text(elements)
    chunks = chunk_elements(elements)
    assert len(chunks) > 1
    assert sum(c.text.count("<command>") for c in chunks) == (0 if legacy_text else 1)

    exported = BeautifulSoup(elements_to_html(chunks, no_group_by_page=True), "html.parser")
    assert exported.get_text().count("<command>") == 1


def test_a_table_is_kept_when_its_html_has_more_text_than_the_chunk():
    chunk = CompositeElement(
        "Item",
        metadata=ElementMetadata(text_as_html="<table><tr><td>Item</td><td>5</td></tr></table>"),
    )

    assert _exported(chunk) == [("table", "Item 5")]
