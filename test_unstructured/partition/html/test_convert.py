# pyright: reportPrivateUsage=false, reportUnknownMemberType=false, reportOptionalMemberAccess=false
# pyright: reportAttributeAccessIssue=false, reportUnknownLambdaType=false
import io
from collections import defaultdict
from copy import deepcopy
from typing import Any, Optional

import pytest
from bs4 import BeautifulSoup, Tag
from pytest_mock import MockerFixture

from unstructured.documents.elements import (
    CodeSnippet,
    Element,
    ElementMetadata,
    ElementType,
    Footer,
    Header,
    Image,
    NarrativeText,
    PageNumber,
    TableChunk,
    Title,
)
from unstructured.partition.common.metadata import set_element_hierarchy
from unstructured.partition.html.convert import (
    HTML_PARSER,
    ElementHtml,
    ImageElementHtml,
    LinkElementHtml,
    ListItemElementHtml,
    TableElementHtml,
    TextElementHtml,
    TitleElementHtml,
    UnorderedListElementHtml,
    _elements_to_html_tags,
    _elements_to_html_tags_by_page,
    _elements_to_html_tags_by_parent,
    _group_element_children,
    elements_to_html,
    group_elements_by_page,
)
from unstructured.partition.html.partition import partition_html


class MockElement(Element):
    def __init__(
        self,
        text: str = "",
        metadata: Optional[ElementMetadata] = None,
        category: str = "",
        id: str = "",
    ) -> None:
        self.text = text
        self.metadata = metadata or ElementMetadata()
        self.category = category
        self._element_id = id


class MockElementMetadata(ElementMetadata):
    def __init__(
        self,
        text_as_html: Optional[str] = None,
        category_depth: Optional[int] = None,
        image_base64: Optional[str] = None,
        image_mime_type: Optional[str] = None,
        url: Optional[str] = None,
        parent_id: Optional[str] = None,
        page_number: Optional[int] = None,
    ) -> None:
        self.text_as_html = text_as_html
        self.category_depth = category_depth
        self.image_base64 = image_base64
        self.image_mime_type = image_mime_type
        self.url = url
        self.parent_id = parent_id
        self.page_number = page_number


@pytest.fixture
def mock_element() -> MockElement:
    metadata = MockElementMetadata(text_as_html="<p>Test Text</p>")
    return MockElement(text="Test Text", metadata=metadata, category="test-category", id="test-id")


@pytest.fixture
def element_html(mock_element: MockElement) -> ElementHtml:
    return ElementHtml(mock_element)


@pytest.fixture
def title_element_html(mock_element: MockElement) -> TitleElementHtml:
    metadata = MockElementMetadata(text_as_html="<p>Test HTML</p>")
    MockElement(text="Test Text", metadata=metadata, category="test-category", id="test-id")
    return TitleElementHtml(mock_element)


@pytest.fixture
def image_element_html(mock_element: MockElement) -> ImageElementHtml:
    return ImageElementHtml(mock_element)


@pytest.fixture
def table_element_html(mock_element: MockElement) -> TableElementHtml:
    return TableElementHtml(mock_element)


@pytest.fixture
def link_element_html(mock_element: MockElement) -> LinkElementHtml:
    return LinkElementHtml(mock_element)


@pytest.fixture
def unordered_list_element_html(mock_element: MockElement) -> UnorderedListElementHtml:
    return UnorderedListElementHtml(mock_element)


@pytest.fixture
def elements_html() -> list[ElementHtml]:
    return [
        ListItemElementHtml(
            MockElement(
                text="Test List Item",
                metadata=MockElementMetadata(page_number=1),
                category=ElementType.LIST_ITEM,
                id="test-element-1",
            )
        ),
        TextElementHtml(
            MockElement(
                text="Test Text",
                metadata=MockElementMetadata(page_number=None),
                category=ElementType.TEXT,
                id="test-element-2",
            )
        ),
        TextElementHtml(
            MockElement(
                text="Test Text",
                metadata=MockElementMetadata(page_number=2),
                category=ElementType.TEXT,
                id="test-element-3",
            )
        ),
        ListItemElementHtml(
            MockElement(
                text="Test List Item",
                metadata=MockElementMetadata(parent_id="test-element-3", page_number=2),
                category=ElementType.LIST_ITEM,
                id="test-element-4",
            )
        ),
        ListItemElementHtml(
            MockElement(
                text="Test List Item",
                metadata=MockElementMetadata(parent_id="test-element-3", page_number=2),
                category=ElementType.LIST_ITEM,
                id="test-element-5",
            )
        ),
        TextElementHtml(
            MockElement(
                text="Test Text",
                metadata=MockElementMetadata(page_number=3),
                category=ElementType.TEXT,
                id="test-element-6",
            )
        ),
        ListItemElementHtml(
            MockElement(
                text="Test List Item Other",
                metadata=MockElementMetadata(parent_id="test-element-6", page_number=3),
                category=ElementType.LIST_ITEM_OTHER,
                id="test-element-7",
            )
        ),
        ListItemElementHtml(
            MockElement(
                text="Test List Item",
                metadata=MockElementMetadata(parent_id="test-element-7", page_number=3),
                category=ElementType.LIST_ITEM,
                id="test-element-8",
            )
        ),
        ListItemElementHtml(
            MockElement(
                text="Test List Item Other",
                metadata=MockElementMetadata(parent_id="test-element-6", page_number=3),
                category=ElementType.LIST_ITEM_OTHER,
                id="test-element-9",
            )
        ),
        TextElementHtml(
            MockElement(
                text="Test Text",
                metadata=MockElementMetadata(parent_id="test-element-6", page_number=3),
                category=ElementType.TEXT,
                id="test-element-10",
            )
        ),
    ]


@pytest.fixture
def elements(elements_html: list[ElementHtml]) -> list[Element]:
    return [el.element for el in elements_html]


@pytest.fixture
def elements_small() -> list[Element]:
    return [
        MockElement(
            text="Test Text 1",
            category=ElementType.TEXT,
            id="test-element-1",
            metadata=MockElementMetadata(page_number=1),
        ),
        MockElement(
            text="Test Text 2",
            category=ElementType.TEXT,
            id="test-element-2",
            metadata=MockElementMetadata(page_number=2),
        ),
    ]


def test_inject_html_element_content(element_html: ElementHtml) -> None:
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("div")
    element_html._inject_html_element_content(tag)
    assert tag.string == "Test Text"


def test_get_text_as_html(element_html: ElementHtml) -> None:
    tag = element_html.get_text_as_html()
    assert isinstance(tag, Tag)
    assert tag.name == "p"
    assert tag.string == "Test Text"


def test_get_children_html(element_html: ElementHtml) -> None:
    soup = BeautifulSoup("", HTML_PARSER)
    parent_tag = soup.new_tag("div")
    child_element = MockElement(text="Child Text")
    child_element_html = ElementHtml(child_element)
    element_html.set_children([child_element_html])
    result_tag = element_html._get_children_html(soup, parent_tag)
    assert result_tag.name == "div"
    assert len(result_tag.contents) == 2
    assert result_tag.contents[1].string == "Child Text"


def test_get_html_element_text_as_html(element_html: ElementHtml) -> None:
    tag = element_html.get_html_element()
    assert isinstance(tag, Tag)
    assert tag.name == "p"
    assert tag.string == "Test Text"
    assert tag["class"] == "test-category"
    assert tag["id"] == "test-id"


def test_get_html_element_no_text_as_html(element_html: ElementHtml) -> None:
    element_html.element.metadata.text_as_html = None
    tag = element_html.get_html_element()
    assert isinstance(tag, Tag)
    assert tag.name == "div"
    assert tag.string == "Test Text"
    assert tag["class"] == "test-category"
    assert tag["id"] == "test-id"


def test_set_children(element_html: ElementHtml) -> None:
    child_element = MockElement(text="Child Text")
    child_element_html = ElementHtml(child_element)
    element_html.set_children([child_element_html])
    assert len(element_html.children) == 1
    assert element_html.children[0].element.text == "Child Text"


def test_title_element_html_tag(title_element_html: TitleElementHtml) -> None:
    assert title_element_html.html_tag == "h1"


@pytest.mark.parametrize(
    ("category_depth", "expected_tag"),
    [
        (None, "h1"),
        (-1, "h1"),
        (0, "h1"),
        (1, "h2"),
        (2, "h3"),
        (5, "h6"),
        (6, "h6"),
        (8, "h6"),
        (99, "h6"),
    ],
)
def test_title_element_html_tag_follows_zero_based_category_depth(
    mock_element: MockElement, category_depth: Optional[int], expected_tag: str
) -> None:
    mock_element.metadata.category_depth = category_depth
    assert TitleElementHtml(mock_element).html_tag == expected_tag


def test_elements_to_html_keeps_the_heading_levels_of_partitioned_html() -> None:
    elements = partition_html(
        text=(
            "<h1>Chapter</h1><p>The chapter starts with this paragraph of text.</p>"
            "<h2>Section</h2><p>The section has a paragraph of its own here.</p>"
            "<h3>Subsection</h3><p>And the subsection has one more paragraph.</p>"
        )
    )

    html = elements_to_html(elements, no_group_by_page=True)

    headings = BeautifulSoup(html, HTML_PARSER).find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
    assert [(h.name, h.get_text(strip=True)) for h in headings] == [
        ("h1", "Chapter"),
        ("h2", "Section"),
        ("h3", "Subsection"),
    ]


def test_elements_to_html_renders_headings_deeper_than_h6_as_h6() -> None:
    # -- e.g. DOCX "Heading 8" and "Heading 9"; an `<h7>` or `<h8>` tag would be dropped by the
    # -- sanitization pass, leaving the text without heading markup --
    elements: list[Element] = [
        Title("Level 7", metadata=ElementMetadata(category_depth=6)),
        Title("Level 8", metadata=ElementMetadata(category_depth=7)),
        Title("Level 9", metadata=ElementMetadata(category_depth=8)),
    ]

    html = elements_to_html(elements, no_group_by_page=True)

    headings = BeautifulSoup(html, HTML_PARSER).find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
    assert [(h.name, h.get_text(strip=True)) for h in headings] == [
        ("h6", "Level 7"),
        ("h6", "Level 8"),
        ("h6", "Level 9"),
    ]


def test_elements_to_html_keeps_docx_heading_levels_through_a_json_round_trip() -> None:
    # -- titles reloaded from stored JSON render from their stored `category_depth` --
    docx = pytest.importorskip("docx")
    from unstructured.partition.docx import partition_docx
    from unstructured.staging.base import elements_from_json, elements_to_json

    document = docx.Document()
    document.add_heading("Report", level=0)
    document.add_paragraph("A short subtitle", style="Subtitle")
    document.add_heading("Background", level=1)
    document.add_paragraph("The background section has a paragraph of body text.")
    document.add_heading("Details", level=2)
    document.add_paragraph("The details section has a paragraph of body text too.")
    file = io.BytesIO()
    document.save(file)
    file.seek(0)

    elements = elements_from_json(text=elements_to_json(partition_docx(file=file)))
    html = elements_to_html(elements, no_group_by_page=True)

    headings = BeautifulSoup(html, HTML_PARSER).find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
    assert [(h.name, h.get_text(strip=True)) for h in headings] == [
        ("h1", "Report"),
        ("h2", "A short subtitle"),
        ("h1", "Background"),
        ("h2", "Details"),
    ]


def test_image_element_html_content(image_element_html: ImageElementHtml) -> None:
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("img")
    image_element_html._inject_html_element_content(tag)
    assert tag["alt"] == "Test Text"


def test_image_element_html_content_with_base64(image_element_html: ImageElementHtml) -> None:
    image_element_html.element.metadata.image_base64 = "base64data"
    image_element_html.element.metadata.image_mime_type = "image/png"
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("img")
    image_element_html._inject_html_element_content(tag)
    assert tag["src"] == "data:image/png;base64,base64data"
    assert tag["alt"] == "Test Text"


def test_table_element_html_attrs(table_element_html: TableElementHtml) -> None:
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("table")
    table_element_html._inject_html_element_attrs(tag)
    assert tag["style"] == "border: 1px solid black; border-collapse: collapse;"


def test_table_element_html_wraps_raw_text_in_a_cell(
    table_element_html: TableElementHtml,
) -> None:
    # -- raw table text must sit inside a `<td>` so HTML5 parsers (e.g. the nh3
    # -- sanitization pass) don't foster-parent it out of the empty table --
    table_element_html.element.metadata.text_as_html = None
    table_element_html.element.text = "cell text"
    tag = table_element_html.get_html_element()
    cell = tag.find("td")
    assert cell is not None
    assert cell.get_text() == "cell text"


def test_elements_to_html_renders_plain_table_chunks_as_tables() -> None:
    """Each plain-text chunk should keep its table structure and content."""
    chunks = [TableChunk("North 12"), TableChunk("South 34")]

    soup = BeautifulSoup(elements_to_html(chunks, no_group_by_page=True), HTML_PARSER)

    assert [cell.get_text(strip=True) for cell in soup.select("table.TableChunk td")] == [
        "North 12",
        "South 34",
    ]


def test_elements_to_html_preserves_existing_cells_in_table_chunks() -> None:
    """A chunk that already has markup should not get an extra wrapper cell."""
    chunk = TableChunk(
        "North 12",
        metadata=ElementMetadata(text_as_html="<table><tr><td>North</td><td>12</td></tr></table>"),
    )

    soup = BeautifulSoup(elements_to_html([chunk], no_group_by_page=True), HTML_PARSER)

    assert [cell.get_text(strip=True) for cell in soup.select("table.TableChunk td")] == [
        "North",
        "12",
    ]


def test_table_element_html_leaves_empty_table_without_a_cell(
    table_element_html: TableElementHtml,
) -> None:
    table_element_html.element.metadata.text_as_html = None
    table_element_html.element.text = ""
    tag = table_element_html.get_html_element()
    assert tag.find("td") is None


def test_elements_to_html_keeps_a_partitioned_table_caption_inside_the_table() -> None:
    elements = partition_html(
        text=(
            "<table>"
            '<caption class="t" onclick="alert(1)">'
            "Quarterly <b>revenue</b><img src=x onerror=alert(2)>"
            "</caption>"
            "<tr><td>EMEA</td></tr>"
            "</table>"
        )
    )

    html = elements_to_html(elements, no_group_by_page=True)

    table = BeautifulSoup(html, HTML_PARSER).find("table")
    assert isinstance(table, Tag)
    caption = table.find("caption", recursive=False)
    assert isinstance(caption, Tag)
    assert caption.get_text(strip=True) == "Quarterly revenue"
    assert caption.attrs == {}
    assert caption.find(True) is None
    assert html.count("Quarterly revenue") == 1
    assert "onerror" not in html
    assert "onclick" not in html


def test_link_element_html_attrs(link_element_html: LinkElementHtml) -> None:
    link_element_html.element.metadata.url = "http://example.com"
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("a")
    link_element_html._inject_html_element_attrs(tag)
    assert tag["href"] == "http://example.com"


def test_unordered_list_element_html(unordered_list_element_html: UnorderedListElementHtml) -> None:
    soup = BeautifulSoup("", HTML_PARSER)
    tag = soup.new_tag("ul")
    child_element = MockElement(text="Child Text")
    child_element_html = ListItemElementHtml(child_element)
    unordered_list_element_html.set_children([child_element_html])
    result_tag = unordered_list_element_html._get_children_html(soup, tag)
    assert result_tag.name == "ul"
    assert len(result_tag.contents) == 1
    assert result_tag.contents[0].name == "li"
    assert result_tag.contents[0].string == "Child Text"


def test_group_element_children(elements_html: list[ElementHtml]) -> None:
    grouped_children = _group_element_children(elements_html)
    assert len(grouped_children) == 7
    assert len(grouped_children[0].children) == 1
    assert grouped_children[0].children[0].element.category == ElementType.LIST_ITEM
    assert len(grouped_children[3].children) == 2
    assert grouped_children[3].children[0].element.category == ElementType.LIST_ITEM
    assert grouped_children[3].children[1].element.category == ElementType.LIST_ITEM
    assert len(grouped_children[5].children) == 3
    assert grouped_children[5].children[0].element.category == ElementType.LIST_ITEM_OTHER
    assert grouped_children[5].children[1].element.category == ElementType.LIST_ITEM
    assert grouped_children[5].children[2].element.category == ElementType.LIST_ITEM_OTHER


def test_elements_to_html_tags_by_parent(
    mocker: MockerFixture, elements_html: list[ElementHtml]
) -> None:
    mocker.patch(
        "unstructured.partition.html.convert._group_element_children",
        side_effect=lambda children: children,
    )
    result = _elements_to_html_tags_by_parent(elements_html)
    assert len(result) == 4
    assert result[0].element.id == "test-element-1"
    assert len(result[0].children) == 0
    assert result[1].element.id == "test-element-2"
    assert len(result[1].children) == 0
    assert result[2].element.id == "test-element-3"
    assert len(result[2].children) == 2
    assert result[2].children[0].element.id == "test-element-4"
    assert result[2].children[1].element.id == "test-element-5"
    assert result[3].element.id == "test-element-6"
    assert len(result[3].children) == 3
    assert result[3].children[0].element.id == "test-element-7"
    assert len(result[3].children[0].children) == 1
    assert result[3].children[0].children[0].element.id == "test-element-8"
    assert result[3].children[1].element.id == "test-element-9"
    assert result[3].children[2].element.id == "test-element-10"


def test_elements_to_html_tags_by_parent_keeps_an_element_whose_parent_is_absent() -> None:
    child = TextElementHtml(Element(metadata=ElementMetadata(parent_id="not-in-these-elements")))
    root = TextElementHtml(Element())

    assert _elements_to_html_tags_by_parent([root, child]) == [root, child]


def test_elements_to_html_keeps_a_heading_child_on_a_later_page() -> None:
    elements = partition_html(
        text=(
            '<h1 data-page-number="1">Heading on page one</h1>'
            '<p data-page-number="2">Paragraph on page two.</p>'
        ),
        languages=[""],
    )
    assert elements[1].metadata.parent_id == elements[0].id

    assert "Paragraph on page two." in elements_to_html(elements)


def test_elements_to_html_tags(mocker: MockerFixture, elements: list[Element]) -> None:
    def _mock_get_html_element(self: ElementHtml, **kwargs: Any):
        return BeautifulSoup(f"<div>{self.element.id}</div>", HTML_PARSER).find()

    mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags_by_parent",
        side_effect=lambda elements: elements,
    )
    mocker.patch(
        "unstructured.partition.html.convert.ElementHtml.get_html_element",
        side_effect=_mock_get_html_element,
        autospec=True,
    )
    result = _elements_to_html_tags(elements)
    assert len(result) == 10
    assert all(isinstance(tag, Tag) for tag in result)
    for i, el in enumerate(result, start=1):
        assert el.string == f"test-element-{i}"


def test_elements_to_html_tags_by_page(mocker: MockerFixture, elements: list[Element]) -> None:
    def _mock_elements_to_html_tags(elements: list[Element], _: bool):
        return [
            BeautifulSoup(f"<div>{element.id}</div>", HTML_PARSER).find() for element in elements
        ]

    def _mock_group_elements_by_page(elements: list[Element]) -> list[list[Element]]:
        pages_dict: defaultdict[int, list[Element]] = defaultdict(list)
        for element in elements:
            if element.metadata.page_number is not None:
                pages_dict[element.metadata.page_number].append(element)
        return list(pages_dict.values())

    mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags",
        side_effect=_mock_elements_to_html_tags,
    )
    mocker.patch(
        "unstructured.partition.html.convert._group_all_elements_by_page",
        side_effect=_mock_group_elements_by_page,
    )
    result = _elements_to_html_tags_by_page(elements)
    assert len(result) == 3
    assert all(isinstance(tag, Tag) for tag in result)
    assert result[0].name == "div"
    assert result[0]["data-page_number"] == 1
    assert len(result[0].contents) == 1
    assert result[0].contents[0].string == "test-element-1"
    assert result[1].name == "div"
    assert result[1]["data-page_number"] == 2
    assert len(result[1].contents) == 3
    for i, el in enumerate(result[1].contents, start=3):
        assert el.string == f"test-element-{i}"
    assert result[2]["data-page_number"] == 3
    assert len(result[2].contents) == 5
    for i, el in enumerate(result[2].contents, start=6):
        assert el.string == f"test-element-{i}"


def test_elements_to_html_tags_by_page_uses_the_real_page_numbers() -> None:
    elements: list[Element] = [
        Title("On page five", metadata=ElementMetadata(page_number=5)),
        Title("On page three", metadata=ElementMetadata(page_number=3)),
        Title("Also on page five", metadata=ElementMetadata(page_number=5)),
    ]

    result = _elements_to_html_tags_by_page(elements)

    assert [tag["data-page_number"] for tag in result] == [5, 3]
    assert [[child.get_text() for child in tag.contents] for tag in result] == [
        ["On page five", "Also on page five"],
        ["On page three"],
    ]


def test_group_elements_by_page(caplog: pytest.LogCaptureFixture, elements: list[Element]) -> None:
    result = group_elements_by_page(elements)
    assert len(result) == 3
    assert len(result[0]) == 1
    assert len(result[1]) == 3
    assert len(result[2]) == 5
    assert result[0][0].id == "test-element-1"
    for i, el in enumerate(result[1], start=3):
        assert el.id == f"test-element-{i}"
    for i, el in enumerate(result[2], start=6):
        assert el.id == f"test-element-{i}"
    assert "Page number is not set for an element test-element-2. Skipping." in caplog.text


@pytest.mark.parametrize(
    ("page_numbers", "expected_value"),
    [
        # -- like HTML, Markdown, email and plain text --
        ([None, None, None], [(None, ["0", "1", "2"])]),
        # -- like a DOCX header and footer --
        ([None, 1, 2, None], [(None, ["0"]), ("1", ["1"]), ("2", ["2", "3"])]),
        ([1, None, 1, 2], [("1", ["0", "1", "2"]), ("2", ["3"])]),
    ],
)
def test_elements_to_html_keeps_elements_without_a_page_number(
    page_numbers: list[int | None], expected_value: list[tuple[str | None, list[str]]]
) -> None:
    elements: list[Element] = [
        NarrativeText(str(i), metadata=ElementMetadata(page_number=n))
        for i, n in enumerate(page_numbers)
    ]

    body = BeautifulSoup(elements_to_html(elements), HTML_PARSER).body

    assert body is not None
    pages = body.find_all("div", recursive=False)
    assert [(p.get("data-page_number"), list(p.stripped_strings)) for p in pages] == expected_value


def test_elements_without_a_page_number_get_the_page_before_them_on_a_round_trip() -> None:
    elements: list[Element] = [
        NarrativeText("Text before the first page.", metadata=ElementMetadata()),
        NarrativeText("Text on page four.", metadata=ElementMetadata(page_number=4)),
        NarrativeText("Text without a page number.", metadata=ElementMetadata()),
    ]

    result = partition_html(text=elements_to_html(elements), languages=["eng"])

    assert [(e.text, e.metadata.page_number) for e in result] == [
        ("Text before the first page.", None),
        ("Text on page four.", 4),
        ("Text without a page number.", 4),
    ]


@pytest.mark.parametrize(
    ("page_numbers", "expected_pages"),
    [
        # -- the list and its items are together, whichever of them has the page number --
        ([1, None, None], ["1", "1", "1"]),
        ([None, None, None], [None, None, None]),
        # -- an item on another page than its list is still in the output, on its own page --
        ([None, 1, None], [None, "1", "1"]),
        ([1, 2, None], ["1", "2", "2"]),
    ],
)
def test_elements_to_html_keeps_children_with_and_without_a_page_number(
    page_numbers: list[int | None], expected_pages: list[str | None]
) -> None:
    parent = Title("Systems", metadata=ElementMetadata(page_number=page_numbers[0]))
    elements: list[Element] = [parent] + [
        NarrativeText(text, metadata=ElementMetadata(page_number=n, parent_id=parent.id))
        for text, n in zip(["Linux", "macOS"], page_numbers[1:])
    ]

    soup = BeautifulSoup(elements_to_html(elements), HTML_PARSER)

    assert soup.body is not None
    assert list(soup.body.stripped_strings) == ["Systems", "Linux", "macOS"]
    pages = soup.body.find_all("div", recursive=False)
    tags = [soup.find(id=e.id) for e in elements]
    assert all(tag is not None for tag in tags)
    page_of_tag = [next(p for p in pages if tag in p.descendants) for tag in tags]
    assert [p.get("data-page_number") for p in page_of_tag] == expected_pages


def test_elements_to_html_keeps_the_text_of_a_markdown_document() -> None:
    pytest.importorskip("markdown")
    from unstructured.partition.md import partition_md

    elements = partition_md(text="# Setup\n\nInstall the package first.\n\n- Linux\n- macOS\n")

    body = BeautifulSoup(elements_to_html(elements), HTML_PARSER).body

    assert body is not None
    assert list(body.stripped_strings) == ["Setup", "Install the package first.", "Linux", "macOS"]


def test_elements_to_html_no_group_by_page(
    mocker: MockerFixture, elements_small: list[Element]
) -> None:
    def _mock_elements_to_html_tags(elements: list[Element], _: bool):
        return [
            BeautifulSoup(f"<div>{element.id}</div>", HTML_PARSER).find() for element in elements
        ]

    mock_elements_to_html_tags = mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags",
        side_effect=_mock_elements_to_html_tags,
    )
    mock_elements_to_html_tags_by_page = mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags_by_page",
    )

    result = elements_to_html(elements_small, exclude_binary_image_data=True, no_group_by_page=True)
    assert "<div>\n   test-element-1\n  </div>" in result
    assert "<div>\n   test-element-2\n  </div>" in result
    assert "data-page_number" not in result
    mock_elements_to_html_tags.assert_called_once_with(elements_small, True)
    mock_elements_to_html_tags_by_page.assert_not_called()


def test_elements_to_html_group_by_page(
    mocker: MockerFixture, elements_small: list[Element]
) -> None:
    def _mock_elements_to_html_tags_by_page(elements: list[Element], _: bool):
        return [
            BeautifulSoup(
                f"<div data-page_number='{element.metadata.page_number}'>{element.id}</div>",
                HTML_PARSER,
            ).find()
            for element in elements
        ]

    mock_elements_to_html_tags_by_page = mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags_by_page",
        side_effect=_mock_elements_to_html_tags_by_page,
    )
    mock_elements_to_html_tags = mocker.patch(
        "unstructured.partition.html.convert._elements_to_html_tags"
    )

    result = elements_to_html(
        elements_small, exclude_binary_image_data=True, no_group_by_page=False
    )
    soup = BeautifulSoup(result, HTML_PARSER)
    assert soup.find("div", {"data-page_number": "1"}).string.strip() == "test-element-1"
    assert soup.find("div", {"data-page_number": "2"}).string.strip() == "test-element-2"
    mock_elements_to_html_tags_by_page.assert_called_once_with(elements_small, True)
    mock_elements_to_html_tags.assert_not_called()


def test_elements_to_html_preserves_page_numbers_when_repartitioned() -> None:
    """Reading a grouped export should recover its original page numbers."""
    elements = [
        Title("First topic", metadata=ElementMetadata(page_number=3)),
        Title("Second topic", metadata=ElementMetadata(page_number=5)),
    ]

    result = partition_html(text=elements_to_html(elements), languages=["eng"])

    assert [(e.text, e.metadata.page_number) for e in result] == [
        ("First topic", 3),
        ("Second topic", 5),
    ]


def test_elements_to_html_invalid_html_template(
    mocker: MockerFixture, elements: list[Element]
) -> None:
    mocker.patch(
        "unstructured.partition.html.convert.HTML_TEMPLATE",
        "<html><head><title>Test</title></head></html>",
    )

    with pytest.raises(ValueError, match="Body tag not found in the HTML template"):
        elements_to_html(elements)


@pytest.mark.parametrize("content_type", ["code", "image"])
def test_elements_to_html_keeps_partitioned_children_of_a_heading_on_another_page(
    content_type: str,
) -> None:
    image_base64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAUAAAAFCAYAAACNbyblAAAAHElEQVQI12P4//8/"
        "w38GIAXDIBKE0DHxgljNBAAO9TXL0Y4OHwAAAABJRU5ErkJggg=="
    )
    content = (
        "<pre>x = 1</pre>"
        if content_type == "code"
        else f'<img src="data:image/png;base64,{image_base64}" alt="Pipeline diagram">'
    )
    elements = partition_html(
        text=(
            '<div data-page-number="1"><h1>Section</h1></div>'
            f'<div data-page-number="2">{content}'
            "<p>The pipeline has three stages.</p>"
            "<h2>Subsection</h2><p>Each stage is described below.</p></div>"
        ),
        extract_image_block_to_payload=True,
        extract_image_block_types=["Image"],
    )
    heading, *page_two = elements
    subsection, subsection_text = page_two[-2:]
    assert [element.category for element in elements] == [
        "Title",
        "CodeSnippet" if content_type == "code" else "Image",
        "NarrativeText",
        "Title",
        "NarrativeText",
    ]
    assert heading.metadata.page_number == 1
    assert all(element.metadata.page_number == 2 for element in page_two)
    assert all(element.metadata.parent_id == heading.id for element in page_two[:-1])
    assert subsection_text.metadata.parent_id == subsection.id
    if content_type == "image":
        assert page_two[0].metadata.image_base64 == image_base64
    before_export = deepcopy([element.to_dict() for element in elements])

    soup = BeautifulSoup(elements_to_html(elements), HTML_PARSER)

    for page_number, page_elements in ((1, [heading]), (2, page_two)):
        page = soup.find("div", {"data-page_number": str(page_number)})
        assert page is not None
        for element in page_elements:
            (tag,) = soup.find_all(id=element.id)
            assert tag.find_parent("div", {"data-page_number": str(page_number)}) is page
            if element.category == "Image":
                assert tag["src"] == f"data:image/png;base64,{image_base64}"
            else:
                assert tag.get_text(strip=True) == element.text
    assert soup.find(id=subsection_text.id).parent is soup.find(id=subsection.id).parent
    assert [element.to_dict() for element in elements] == before_export


@pytest.mark.parametrize("content_class", [CodeSnippet, Image, PageNumber, Footer])
def test_elements_to_html_keeps_children_of_a_header_on_another_page(content_class) -> None:
    header = Header("Section", metadata=ElementMetadata(page_number=1))
    content = content_class("Pipeline", metadata=ElementMetadata(page_number=2))
    following = NarrativeText(
        "The pipeline has three stages.", metadata=ElementMetadata(page_number=2)
    )
    subsection = Title("Subsection", metadata=ElementMetadata(page_number=2))
    subsection_text = NarrativeText(
        "Each stage is described below.", metadata=ElementMetadata(page_number=2)
    )
    elements = set_element_hierarchy([header, content, following, subsection, subsection_text])
    assert content.metadata.parent_id == header.id
    assert following.metadata.parent_id == header.id
    assert subsection.metadata.parent_id == header.id
    assert subsection_text.metadata.parent_id == subsection.id
    before_export = deepcopy([element.to_dict() for element in elements])

    soup = BeautifulSoup(elements_to_html(elements), HTML_PARSER)

    page_two = soup.find("div", {"data-page_number": "2"})
    for element in (content, following, subsection, subsection_text):
        (tag,) = soup.find_all(id=element.id)
        assert tag.find_parent("div", {"data-page_number": "2"}) is page_two
    assert soup.find(id=subsection_text.id).parent is soup.find(id=subsection.id).parent
    assert [element.to_dict() for element in elements] == before_export
