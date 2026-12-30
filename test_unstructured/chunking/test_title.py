# pyright: reportPrivateUsage=false

"""Test suite for the `unstructured.chunking.title` module."""

from __future__ import annotations

from typing import Any, Optional

import pytest

from test_unstructured.unit_utils import FixtureRequest, Mock, function_mock, input_path
from unstructured.chunking.base import CHUNK_MULTI_PAGE_DEFAULT
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import (
    SECTION_TITLE_MAX_CHARS,
    _ByTitleChunkingOptions,
    chunk_by_title,
    iter_chunks_by_title,
)
from unstructured.documents.coordinates import CoordinateSystem, PixelSpace, PointSpace
from unstructured.documents.elements import (
    CheckBox,
    CompositeElement,
    CoordinatesMetadata,
    DataSourceMetadata,
    Element,
    ElementMetadata,
    Image,
    ListItem,
    PageBreak,
    Points,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.partition.common.metadata import mark_as_attachment_element, new_attachment_id
from unstructured.partition.html import partition_html
from unstructured.staging.base import elements_from_json, elements_to_json

# ================================================================================================
# INTEGRATION-TESTS
# ================================================================================================
# These test `chunk_by_title()` as an integrated whole, calling `chunk_by_title()` and inspecting
# the outputs.
# ================================================================================================


def test_it_chunks_text_followed_by_table_together_when_both_fit():
    elements = elements_from_json(input_path("chunking/title_table_200.json"))

    chunks = chunk_by_title(elements, combine_text_under_n_chars=0)

    assert len(chunks) == 2
    assert isinstance(chunks[0], CompositeElement)
    assert isinstance(chunks[1], Table)


def test_it_chunks_table_followed_by_text_together_when_both_fit():
    elements = elements_from_json(input_path("chunking/table_text_200.json"))

    # -- disable chunk combining so we test pre-chunking behavior, not chunk-combining --
    chunks = chunk_by_title(elements, combine_text_under_n_chars=0)

    assert len(chunks) == 2
    assert isinstance(chunks[0], Table)
    assert isinstance(chunks[1], CompositeElement)


def test_it_splits_oversized_table():
    elements = elements_from_json(input_path("chunking/table_2000.json"))

    chunks = chunk_by_title(elements)

    assert len(chunks) == 5
    assert all(isinstance(chunk, TableChunk) for chunk in chunks)


def test_skip_table_chunking_passes_oversized_table_through_unchanged():
    elements = elements_from_json(input_path("chunking/table_2000.json"))

    chunks = chunk_by_title(elements, skip_table_chunking=True)

    assert len(chunks) == 1
    assert isinstance(chunks[0], Table)


def test_skip_table_chunking_does_not_combine_table_with_adjacent_text():
    table_text = "cell " * 200
    table = Table(table_text.strip())
    text_before = Text("Hello world")
    text_after = Text("Goodbye world")

    chunks = chunk_by_title(
        [text_before, table, text_after],
        max_characters=5000,
        combine_text_under_n_chars=5000,
        skip_table_chunking=True,
    )

    assert isinstance(chunks[0], CompositeElement)
    assert isinstance(chunks[1], Table)
    assert isinstance(chunks[2], CompositeElement)
    assert chunks[1].text == table_text.strip()


@pytest.mark.parametrize("image_type", ["Figure", "Picture", "Image"])
def test_skip_element_types_keeps_empty_images_between_sections(image_type: str) -> None:
    """A skipped image retains its payload and separates even short, combinable sections."""
    image = Image("", metadata=ElementMetadata(image_base64="payload"))
    elements = [Title("A"), Text("Before"), image, Title("B"), Text("After")]

    before, middle, after = chunk_by_title(
        elements,
        skip_element_types=[image_type],
        include_orig_elements=False,
        overlap=3,
        overlap_all=True,
    )

    assert isinstance(before, CompositeElement)
    assert before.text == "A\n\nBefore"
    assert middle is image
    assert middle.metadata.image_base64 == "payload"
    assert isinstance(after, CompositeElement)
    assert after.text == "B\n\nAfter"


def test_skip_element_types_passes_consecutive_elements_through_in_order() -> None:
    """Selected types bypass splitting and combining, even with table isolation disabled."""
    table = Table("cell " * 20)
    checkbox = CheckBox(checked=True)

    first, second, last = chunk_by_title(
        iter([table, checkbox, Text("After")]),
        skip_element_types=["Table", "CheckBox"],
        isolate_table=False,
        max_characters=20,
    )

    assert first is table
    assert second is checkbox
    assert isinstance(last, CompositeElement)
    assert last.text == "After"


def test_skipped_table_drops_chunked_parent_without_changing_source() -> None:
    """A heading folded into a composite no longer exists as a parent in the output."""
    heading, table = partition_html(
        text="<h1>Results</h1><table><tr><td>a</td><td>1</td></tr></table>"
    )
    assert table.metadata.parent_id == heading.id

    section, result = chunk_by_title(
        [heading, table], skip_element_types=["Table"], include_orig_elements=False
    )

    assert isinstance(section, CompositeElement)
    assert isinstance(result, Table)
    assert result.id == table.id
    assert result.metadata.parent_id is None
    assert table.metadata.parent_id == heading.id


@pytest.mark.parametrize("skip_table_chunking", [False, True])
def test_skipped_table_keeps_a_skipped_parent_across_chunked_text(
    skip_table_chunking: bool,
) -> None:
    """A parent can occur in an earlier run of passed-through elements."""
    heading = Title("Results")
    table = Table("a 1", metadata=ElementMetadata(parent_id=heading.id))

    parent, _, child = iter_chunks_by_title(
        iter([heading, Text("Details"), table]),
        skip_element_types=["Title"] if skip_table_chunking else ["Title", "Table"],
        skip_table_chunking=skip_table_chunking,
    )

    assert parent is heading
    assert child is table
    assert child.metadata.parent_id == parent.id


def test_leading_textless_image_before_a_skipped_title_keeps_its_payload() -> None:
    """The first run can also be left without a neighboring text chunk."""
    image = Image("", metadata=ElementMetadata(image_base64="payload"))

    first, _ = chunk_by_title([image, Title("A")], skip_element_types=["Title"])

    assert first is image


def test_textless_image_between_skipped_titles_keeps_its_payload() -> None:
    """An isolated image has no neighboring chunk to carry it as an original element."""
    image = Image("", metadata=ElementMetadata(image_base64="payload"))

    first, middle, last = chunk_by_title(
        [Title("A"), image, Title("B")], skip_element_types=["Title"]
    )

    assert (first.text, last.text) == ("A", "B")
    assert middle is image
    assert middle.metadata.image_base64 == "payload"


@pytest.mark.parametrize("image_first", [True, False])
def test_textless_image_next_to_table_stays_in_order(image_first: bool) -> None:
    """The table forms a chunk of its own and cannot hold the image as an original."""
    heading = Title("A")
    image = Image("", metadata=ElementMetadata(image_base64="payload", parent_id=heading.id))
    table = Table("a 1")
    pair = [image, table] if image_first else [table, image]

    first, left, right, last = chunk_by_title(
        [heading, *pair, Title("B")], skip_element_types=["Title"]
    )

    assert (first.text, last.text) == ("A", "B")
    picture, cells = (left, right) if image_first else (right, left)
    assert picture is image
    assert picture.metadata.parent_id == first.id
    assert picture.metadata.image_base64 == "payload"
    assert isinstance(cells, Table)
    assert cells.text == "a 1"


def test_empty_pre_chunks_preserve_originals_and_clear_stale_parents() -> None:
    """Elements without an output chunk use the same parent rules as skipped elements."""
    empty_table = Table("", metadata=ElementMetadata(parent_id="missing"))
    page_break = PageBreak("")

    _, table, boundary, _ = iter_chunks_by_title(
        [Title("A"), empty_table, page_break, Title("B")], skip_element_types=["Title"]
    )

    assert isinstance(table, Table)
    assert table.id == empty_table.id
    assert table.metadata.parent_id is None
    assert empty_table.metadata.parent_id == "missing"
    assert boundary is page_break


def test_textless_image_with_following_text_stays_in_the_chunk_originals() -> None:
    """Only a run with no chunkable content needs a fallback."""
    image = Image("", metadata=ElementMetadata(image_base64="payload"))
    text = Text("Details")

    _, section = chunk_by_title([Title("A"), image, text], skip_element_types=["Title"])

    assert isinstance(section, CompositeElement)
    assert section.metadata.orig_elements == [image, text]


def test_skip_element_types_matches_serialized_categories() -> None:
    """Plain text is serialized as UncategorizedText, distinct from CheckBox and NarrativeText."""
    text = Text("Body")

    first, second = chunk_by_title(
        [text, CheckBox(checked=True), Title("Next")], skip_element_types=["UncategorizedText"]
    )

    assert first is text
    assert isinstance(second, CompositeElement)
    assert second.text == "Next"


def test_skip_element_types_starts_a_fresh_page_tracker_after_a_skipped_element() -> None:
    """A run starting without a page number uses page one just as a new document would."""
    elements = [
        Text("Before", metadata=ElementMetadata(page_number=2)),
        Image("Figure"),
        Text("After"),
        Text("Next page", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_title(elements, skip_element_types=["Image"], multipage_sections=False)

    assert [chunk.text for chunk in chunks] == ["Before", "Figure", "After", "Next page"]


def test_iter_chunks_by_title_captures_skip_types_before_iteration() -> None:
    """Changing the input list later does not change how a document is chunked."""
    image = Image("Figure")
    elements = iter([image])
    skip_types = ["Image"]

    chunks = iter_chunks_by_title(elements, skip_element_types=skip_types)
    skip_types.clear()

    assert next(chunks) is image


@pytest.mark.parametrize(
    "invalid", ["Image", [None], ["table"], ["Title", "Link"], ["Text"], ["Footnote"]]
)
def test_skip_element_types_rejects_invalid_types_eagerly(invalid: Any) -> None:
    """Invalid type lists fail before consuming any elements from a lazy source."""
    with pytest.raises(ValueError, match="skip_element_types"):
        iter_chunks_by_title([], skip_element_types=invalid)


def test_it_repeats_table_headers_by_default_but_can_opt_out():
    table_html = (
        "<table>"
        "<thead>"
        "<tr><th>Header A</th><th>Header B</th></tr>"
        "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
        "</thead>"
        "<tbody>"
        "<tr><td>Body 1</td><td>Alpha</td></tr>"
        "<tr><td>Body 2</td><td>Bravo</td></tr>"
        "<tr><td>Body 3</td><td>Charlie</td></tr>"
        "<tr><td>Body 4</td><td>Delta</td></tr>"
        "</tbody>"
        "</table>"
    )
    table_text = (
        "Header A Header B\n"
        "Subhead A Subhead B\n"
        "Body 1 Alpha\n"
        "Body 2 Bravo\n"
        "Body 3 Charlie\n"
        "Body 4 Delta"
    )
    table = Table(table_text, metadata=ElementMetadata(text_as_html=table_html))

    repeated_header_chunks = chunk_by_title(
        [table], combine_text_under_n_chars=0, max_characters=55
    )
    opt_out_chunks = chunk_by_title(
        [table],
        combine_text_under_n_chars=0,
        max_characters=55,
        repeat_table_headers=False,
    )

    assert len(repeated_header_chunks) == 4
    assert all(isinstance(chunk, TableChunk) for chunk in repeated_header_chunks)
    assert [chunk.text for chunk in repeated_header_chunks] == [
        "Header A Header B Subhead A Subhead B Body 1 Alpha",
        "Header A Header B Subhead A Subhead B Body 2 Bravo",
        "Header A Header B Subhead A Subhead B Body 3 Charlie",
        "Header A Header B Subhead A Subhead B Body 4 Delta",
    ]
    assert [chunk.text for chunk in opt_out_chunks] == [
        "Header A Header B Subhead A Subhead B Body 1 Alpha",
        "Body 2 Bravo Body 3 Charlie Body 4 Delta",
    ]


def test_it_starts_new_chunk_for_table_after_full_text_chunk():
    elements = elements_from_json(input_path("chunking/long_text_table_200.json"))

    chunks = chunk_by_title(elements, max_characters=250)

    assert len(chunks) == 2
    assert [type(chunk) for chunk in chunks] == [CompositeElement, Table]


def test_it_starts_new_chunk_for_text_after_full_table_chunk():
    elements = elements_from_json(input_path("chunking/full_table_long_text_250.json"))

    chunks = chunk_by_title(elements, max_characters=250)

    assert len(chunks) == 2
    assert [type(chunk) for chunk in chunks] == [Table, CompositeElement]


def test_it_splits_a_large_text_element_into_multiple_chunks():
    elements: list[Element] = [
        Title("Introduction"),
        Text(
            "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed lectus"
            " porta volutpat.",
        ),
    ]

    chunks = chunk_by_title(elements, max_characters=50)

    assert chunks == [
        CompositeElement("Introduction"),
        CompositeElement("Lorem ipsum dolor sit amet consectetur adipiscing"),
        CompositeElement("elit. In rhoncus ipsum sed lectus porta volutpat."),
    ]


def test_it_splits_elements_by_title_and_table():
    elements: list[Element] = [
        Title("A Great Day"),
        Text("Today is a great day."),
        Text("It is sunny outside."),
        Table("Heading\nCell text"),
        Title("An Okay Day"),
        Text("Today is an okay day."),
        Text("It is rainy outside."),
        Title("A Bad Day"),
        Text("Today is a bad day."),
        Text("It is storming outside."),
        CheckBox(),
    ]

    chunks = chunk_by_title(elements, combine_text_under_n_chars=0, include_orig_elements=True)

    assert len(chunks) == 4
    # --
    chunk = chunks[0]
    assert isinstance(chunk, CompositeElement)
    assert chunk.metadata.orig_elements == [
        Title("A Great Day"),
        Text("Today is a great day."),
        Text("It is sunny outside."),
    ]
    # --
    chunk = chunks[1]
    assert isinstance(chunk, Table)
    assert len(chunk.metadata.orig_elements) == 1
    assert isinstance(chunk.metadata.orig_elements[0], Table)
    assert chunk.metadata.orig_elements[0].text == "Heading\nCell text"
    # --
    chunk = chunks[2]
    assert isinstance(chunk, CompositeElement)
    assert chunk.metadata.orig_elements == [
        Title("An Okay Day"),
        Text("Today is an okay day."),
        Text("It is rainy outside."),
    ]
    # --
    chunk = chunks[3]
    assert isinstance(chunk, CompositeElement)
    assert chunk.metadata.orig_elements == [
        Title("A Bad Day"),
        Text("Today is a bad day."),
        Text("It is storming outside."),
        CheckBox(),
    ]


def test_chunk_by_title():
    elements: list[Element] = [
        Title("A Great Day", metadata=ElementMetadata(emphasized_text_contents=["Day"])),
        Text("Today is a great day.", metadata=ElementMetadata(emphasized_text_contents=["day"])),
        Text("It is sunny outside."),
        Table("Heading\nCell text"),
        Title("An Okay Day"),
        Text("Today is an okay day."),
        Text("It is rainy outside."),
        Title("A Bad Day"),
        Text("Today is a bad day."),
        Text("It is storming outside."),
        CheckBox(),
    ]

    chunks = chunk_by_title(elements, combine_text_under_n_chars=0, include_orig_elements=False)

    assert len(chunks) == 4
    assert chunks[0] == CompositeElement(
        "A Great Day\n\nToday is a great day.\n\nIt is sunny outside."
    )
    assert isinstance(chunks[1], Table)
    assert chunks[1].text == "Heading\nCell text"
    assert chunks[2] == CompositeElement(
        "An Okay Day\n\nToday is an okay day.\n\nIt is rainy outside."
    )
    assert chunks[3] == CompositeElement(
        "A Bad Day\n\nToday is a bad day.\n\nIt is storming outside."
    )
    assert chunks[0].metadata == ElementMetadata(emphasized_text_contents=["Day", "day"])


def test_chunk_by_title_separates_by_page_number():
    elements: list[Element] = [
        Title("A Great Day", metadata=ElementMetadata(page_number=1)),
        Text("Today is a great day.", metadata=ElementMetadata(page_number=2)),
        Text("It is sunny outside.", metadata=ElementMetadata(page_number=2)),
        Table("Heading\nCell text"),
        Title("An Okay Day"),
        Text("Today is an okay day."),
        Text("It is rainy outside."),
        Title("A Bad Day"),
        Text("Today is a bad day."),
        Text("It is storming outside."),
        CheckBox(),
    ]
    chunks = chunk_by_title(elements, multipage_sections=False, combine_text_under_n_chars=0)

    assert len(chunks) == 5
    assert chunks[0] == CompositeElement("A Great Day")
    assert chunks[1] == CompositeElement("Today is a great day.\n\nIt is sunny outside.")
    assert isinstance(chunks[2], Table)
    assert chunks[2].text == "Heading\nCell text"
    assert chunks[3] == CompositeElement(
        "An Okay Day\n\nToday is an okay day.\n\nIt is rainy outside."
    )
    assert chunks[4] == CompositeElement(
        "A Bad Day\n\nToday is a bad day.\n\nIt is storming outside."
    )


@pytest.mark.parametrize("combine_text_under_n_chars", [None, 0, 100, 500])
def test_chunk_by_title_does_not_combine_across_pages_when_multipage_sections_is_false(
    combine_text_under_n_chars: Optional[int],
):
    elements: list[Element] = [
        Text("Page one.", metadata=ElementMetadata(page_number=1)),
        Text("Page two.", metadata=ElementMetadata(page_number=2)),
        Text("Still page two."),
        Text("Page three.", metadata=ElementMetadata(page_number=3)),
    ]

    chunks = chunk_by_title(
        elements,
        multipage_sections=False,
        combine_text_under_n_chars=combine_text_under_n_chars,
    )

    assert [(c.text, c.metadata.page_number) for c in chunks] == [
        ("Page one.", 1),
        ("Page two.\n\nStill page two.", 2),
        ("Page three.", 3),
    ]


def test_chunk_by_title_still_combines_sections_within_a_page_when_multipage_sections_is_false():
    elements: list[Element] = [
        Title("Intro", metadata=ElementMetadata(page_number=1)),
        Title("Scope", metadata=ElementMetadata(page_number=1)),
        # -- no page-number, continues page 1 --
        Title("Terms"),
        Title("Methods", metadata=ElementMetadata(page_number=2)),
        Title("Results", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_title(elements, multipage_sections=False)

    assert [c.text for c in chunks] == ["Intro\n\nScope\n\nTerms", "Methods\n\nResults"]


def test_chunk_by_title_combines_across_pages_by_default():
    elements: list[Element] = [
        Title("Intro", metadata=ElementMetadata(page_number=1)),
        Title("Methods", metadata=ElementMetadata(page_number=2)),
    ]

    assert [c.text for c in chunk_by_title(elements)] == ["Intro\n\nMethods"]


@pytest.mark.parametrize(
    ("page_numbers", "expected_value"),
    [
        # -- a document that starts without a page-number starts on page 1 --
        ([None, 1], ["0\n\n1"]),
        ([None, 2], ["0", "1"]),
        # -- a page is not forgotten when a section on it has no page-number --
        ([2, None, 2], ["0\n\n1\n\n2"]),
        ([2, None, 3], ["0\n\n1", "2"]),
        # -- a decreasing page-number is a page-break too --
        ([2, 1], ["0", "1"]),
    ],
)
def test_chunk_by_title_combines_on_the_same_pages_it_breaks_on(
    page_numbers: list[Optional[int]], expected_value: list[str]
):
    elements: list[Element] = [
        Title(str(i), metadata=ElementMetadata(page_number=n)) for i, n in enumerate(page_numbers)
    ]

    chunks = chunk_by_title(elements, multipage_sections=False)

    assert [c.text for c in chunks] == expected_value


def test_chunk_by_title_does_not_combine_an_empty_image_with_the_prior_page():
    """The page-number of an empty image is used even when it is reduced to its metadata."""
    elements: list[Element] = [
        Text("Page one.", metadata=ElementMetadata(page_number=1)),
        Image("", metadata=ElementMetadata(page_number=2)),
        Text("Page two."),
    ]

    chunks = chunk_by_title(elements, multipage_sections=False, include_orig_elements=False)

    assert [(c.text, c.metadata.page_number) for c in chunks] == [
        ("Page one.", 1),
        ("Page two.", 2),
    ]


def test_chunk_by_title_groups_across_pages():
    elements: list[Element] = [
        Title("A Great Day", metadata=ElementMetadata(page_number=1)),
        Text("Today is a great day.", metadata=ElementMetadata(page_number=2)),
        Text("It is sunny outside.", metadata=ElementMetadata(page_number=2)),
        Table("Heading\nCell text"),
        Title("An Okay Day"),
        Text("Today is an okay day."),
        Text("It is rainy outside."),
        Title("A Bad Day"),
        Text("Today is a bad day."),
        Text("It is storming outside."),
        CheckBox(),
    ]
    chunks = chunk_by_title(elements, multipage_sections=True, combine_text_under_n_chars=0)

    assert len(chunks) == 4
    assert chunks[0] == CompositeElement(
        "A Great Day\n\nToday is a great day.\n\nIt is sunny outside."
    )
    assert isinstance(chunks[1], Table)
    assert chunks[1].text == "Heading\nCell text"
    assert chunks[2] == CompositeElement(
        "An Okay Day\n\nToday is an okay day.\n\nIt is rainy outside."
    )
    assert chunks[3] == CompositeElement(
        "A Bad Day\n\nToday is a bad day.\n\nIt is storming outside."
    )


def test_add_chunking_strategy_on_partition_html():
    filename = "example-docs/example-10k-1p.html"
    chunk_elements = partition_html(filename, chunking_strategy="by_title")
    elements = partition_html(filename)
    chunks = chunk_by_title(elements)
    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_add_chunking_strategy_respects_max_characters():
    filename = "example-docs/example-10k-1p.html"
    chunk_elements = partition_html(
        filename,
        chunking_strategy="by_title",
        combine_text_under_n_chars=0,
        new_after_n_chars=50,
        max_characters=100,
    )
    elements = partition_html(filename)
    chunks = chunk_by_title(
        elements,
        combine_text_under_n_chars=0,
        new_after_n_chars=50,
        max_characters=100,
    )

    for chunk in chunks:
        assert isinstance(chunk, Text)
        assert len(chunk.text) <= 100
    for chunk_element in chunk_elements:
        assert isinstance(chunk_element, Text)
        assert len(chunk_element.text) <= 100
    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_add_chunking_strategy_forwards_skip_element_types() -> None:
    """A partitioner can keep headings separate from the body via the by-title strategy."""
    chunks = partition_html(
        text="<h1>Introduction</h1><p>First paragraph.</p>",
        chunking_strategy="by_title",
        skip_element_types=["Title"],
    )

    assert [chunk.category for chunk in chunks] == ["Title", "CompositeElement"]
    assert [chunk.text for chunk in chunks] == ["Introduction", "First paragraph."]


def test_add_chunking_strategy_forwards_repeat_table_headers():
    filename = "example-docs/example-10k-1p.html"
    chunk_elements = partition_html(
        filename,
        chunking_strategy="by_title",
        repeat_table_headers=False,
    )
    elements = partition_html(filename)
    chunks = chunk_by_title(elements, repeat_table_headers=False)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_chunk_by_title_drops_detection_class_prob():
    elements: list[Element] = [
        Title(
            "A Great Day",
            metadata=ElementMetadata(
                detection_class_prob=0.5,
            ),
        ),
        Text(
            "Today is a great day.",
            metadata=ElementMetadata(
                detection_class_prob=0.62,
            ),
        ),
        Text(
            "It is sunny outside.",
            metadata=ElementMetadata(
                detection_class_prob=0.73,
            ),
        ),
        Title(
            "An Okay Day",
            metadata=ElementMetadata(
                detection_class_prob=0.84,
            ),
        ),
        Text(
            "Today is an okay day.",
            metadata=ElementMetadata(
                detection_class_prob=0.95,
            ),
        ),
    ]
    chunks = chunk_by_title(elements, combine_text_under_n_chars=0)
    assert str(chunks[0]) == str(
        CompositeElement("A Great Day\n\nToday is a great day.\n\nIt is sunny outside."),
    )
    assert str(chunks[1]) == str(CompositeElement("An Okay Day\n\nToday is an okay day."))


def test_chunk_by_title_drops_extra_metadata():
    elements: list[Element] = [
        Title(
            "A Great Day",
            metadata=ElementMetadata(
                coordinates=CoordinatesMetadata(
                    points=(
                        (0.1, 0.1),
                        (0.2, 0.1),
                        (0.1, 0.2),
                        (0.2, 0.2),
                    ),
                    system=CoordinateSystem(width=0.1, height=0.1),
                ),
            ),
        ),
        Text(
            "Today is a great day.",
            metadata=ElementMetadata(
                coordinates=CoordinatesMetadata(
                    points=(
                        (0.2, 0.2),
                        (0.3, 0.2),
                        (0.2, 0.3),
                        (0.3, 0.3),
                    ),
                    system=CoordinateSystem(width=0.2, height=0.2),
                ),
            ),
        ),
        Text(
            "It is sunny outside.",
            metadata=ElementMetadata(
                coordinates=CoordinatesMetadata(
                    points=(
                        (0.3, 0.3),
                        (0.4, 0.3),
                        (0.3, 0.4),
                        (0.4, 0.4),
                    ),
                    system=CoordinateSystem(width=0.3, height=0.3),
                ),
            ),
        ),
        Title(
            "An Okay Day",
            metadata=ElementMetadata(
                coordinates=CoordinatesMetadata(
                    points=(
                        (0.3, 0.3),
                        (0.4, 0.3),
                        (0.3, 0.4),
                        (0.4, 0.4),
                    ),
                    system=CoordinateSystem(width=0.3, height=0.3),
                ),
            ),
        ),
        Text(
            "Today is an okay day.",
            metadata=ElementMetadata(
                coordinates=CoordinatesMetadata(
                    points=(
                        (0.4, 0.4),
                        (0.5, 0.4),
                        (0.4, 0.5),
                        (0.5, 0.5),
                    ),
                    system=CoordinateSystem(width=0.4, height=0.4),
                ),
            ),
        ),
    ]

    chunks = chunk_by_title(elements, combine_text_under_n_chars=0)

    assert str(chunks[0]) == str(
        CompositeElement("A Great Day\n\nToday is a great day.\n\nIt is sunny outside."),
    )

    assert str(chunks[1]) == str(CompositeElement("An Okay Day\n\nToday is an okay day."))


@pytest.fixture()
def page_elements() -> list[Text]:
    """Two text regions from different positions on the same PDF page."""
    return [
        Text(
            text,
            metadata=ElementMetadata(
                filename="source.pdf",
                file_directory="docs",
                page_number=1,
                coordinates=CoordinatesMetadata(points, PixelSpace(100, 100)),
            ),
        )
        for text, points in (
            ("First region", ((20, 10), (20, 30), (75, 30), (75, 10))),
            ("Second region", ((10, 40), (10, 65), (90, 65), (90, 40))),
        )
    ]


@pytest.mark.parametrize(
    ("system_type", "expected_points"),
    [
        (PixelSpace, ((10, 10), (10, 65), (90, 65), (90, 10))),
        (PointSpace, ((10, 65), (10, 10), (90, 10), (90, 65))),
    ],
)
@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunk_coordinates_enclose_the_elements_on_the_page(
    page_elements: list[Text],
    system_type: type[CoordinateSystem],
    expected_points: Points,
    include_orig_elements: bool,
) -> None:
    """The box follows the source orientation, independent of original-element retention."""
    for element in page_elements:
        assert element.metadata.coordinates is not None
        element.metadata.coordinates.system = system_type(100, 100)

    (chunk,) = chunk_by_title(
        page_elements, multipage_sections=False, include_orig_elements=include_orig_elements
    )

    assert chunk.metadata.coordinates == CoordinatesMetadata(expected_points, system_type(100, 100))
    assert chunk.metadata.orig_elements == (page_elements if include_orig_elements else None)


def test_chunk_coordinates_ignore_an_empty_page_break(page_elements: list[Text]) -> None:
    """A page-break marker contributes no text or geometry to the streaming result."""
    elements = [*page_elements, PageBreak("", metadata=ElementMetadata(page_number=1))]

    (chunk,) = iter_chunks_by_title(elements, multipage_sections=False)

    assert chunk.metadata.coordinates == CoordinatesMetadata(
        ((10, 10), (10, 65), (90, 65), (90, 10)), PixelSpace(100, 100)
    )


def test_chunk_coordinates_stay_on_their_own_page(page_elements: list[Text]) -> None:
    page_elements[1].metadata.page_number = 2

    first, second = chunk_by_title(page_elements, multipage_sections=False)

    assert first.metadata.page_number == 1
    assert first.metadata.coordinates == page_elements[0].metadata.coordinates
    assert second.metadata.page_number == 2
    assert second.metadata.coordinates == page_elements[1].metadata.coordinates


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("page_number", None),
        ("url", "https://example.org/other.pdf"),
        ("data_source", DataSourceMetadata(record_locator={"path": "other/source.pdf"})),
        ("coordinates", None),
        ("coordinates", CoordinatesMetadata(None, None)),
        ("coordinates", CoordinatesMetadata(((float("nan"), 40), (90, 65)), PixelSpace(100, 100))),
        ("coordinates", CoordinatesMetadata(((10, 40), (90, 65)), PixelSpace(200, 100))),
        ("coordinates", CoordinatesMetadata(((10, 40), (90, 65)), PointSpace(100, 100))),
        (
            "coordinates",
            CoordinatesMetadata.from_dict(
                {
                    "points": [[10]],
                    "system": "PixelSpace",
                    "layout_width": 100,
                    "layout_height": 100,
                }
            ),
        ),
        (
            "coordinates",
            CoordinatesMetadata.from_dict(
                {
                    "points": [["x", 5]],
                    "system": "PixelSpace",
                    "layout_width": 100,
                    "layout_height": 100,
                }
            ),
        ),
    ],
)
def test_chunk_coordinates_require_a_common_page_and_coordinate_system(
    page_elements: list[Text], field: str, value: Any
) -> None:
    """Even recombined short sections must share a document, page and coordinate frame."""
    setattr(page_elements[1].metadata, field, value)

    (chunk,) = chunk_by_title(
        page_elements, multipage_sections=False, combine_text_under_n_chars=500
    )

    assert chunk.text == "First region\n\nSecond region"
    assert chunk.metadata.coordinates is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("filename", "other.pdf"),
        ("file_directory", "other"),
        ("attached_to_filename", "other.eml"),
    ],
)
def test_short_sections_of_different_source_documents_are_not_recombined(
    page_elements: list[Text], field: str, value: Any
) -> None:
    """Elements of another document start a new chunk, so each keeps its own coordinates."""
    setattr(page_elements[1].metadata, field, value)

    first, second = chunk_by_title(
        page_elements, multipage_sections=False, combine_text_under_n_chars=500
    )

    assert first.text == "First region"
    assert first.metadata.coordinates == page_elements[0].metadata.coordinates
    assert second.text == "Second region"
    assert second.metadata.coordinates == page_elements[1].metadata.coordinates


def test_chunk_coordinates_are_omitted_by_default(page_elements: list[Text]) -> None:
    """The default title and basic strategies retain their existing metadata."""
    (title_chunk,) = chunk_by_title(page_elements)
    (basic_chunk,) = chunk_elements(page_elements)

    assert title_chunk.metadata.coordinates is None
    assert basic_chunk.metadata.coordinates is None


def test_chunk_coordinates_are_omitted_when_text_is_split(page_elements: list[Text]) -> None:
    """Character ranges split from one element have no known individual bounds."""
    chunks = chunk_by_title([page_elements[0]], multipage_sections=False, max_characters=6)

    assert [chunk.text for chunk in chunks] == ["First", "region"]
    assert all(chunk.metadata.coordinates is None for chunk in chunks)


def test_chunk_coordinates_are_omitted_when_text_from_the_previous_chunk_overlaps(
    page_elements: list[Text],
) -> None:
    """A carried suffix has no separate bounds to combine with those of the new text."""
    first, second = chunk_by_title(
        page_elements,
        multipage_sections=False,
        combine_text_under_n_chars=0,
        new_after_n_chars=5,
        overlap=6,
        overlap_all=True,
    )

    assert first.metadata.coordinates == page_elements[0].metadata.coordinates
    assert second.text == "region\n\nSecond region"
    assert second.metadata.coordinates is None


def test_it_considers_separator_length_when_pre_chunking():
    """PreChunker includes length of separators when computing remaining space."""
    elements: list[Element] = [
        Title("Chunking Priorities"),  # 19 chars
        ListItem("Divide text into manageable chunks"),  # 34 chars
        ListItem("Preserve semantic boundaries"),  # 28 chars
        ListItem("Minimize mid-text chunk-splitting"),  # 33 chars
    ]  # 114 chars total but 120 chars with separators

    chunks = chunk_by_title(elements, max_characters=115)

    assert chunks == [
        CompositeElement(
            "Chunking Priorities"
            "\n\nDivide text into manageable chunks"
            "\n\nPreserve semantic boundaries",
        ),
        CompositeElement("Minimize mid-text chunk-splitting"),
    ]


# ================================================================================================
# UNIT-TESTS
# ================================================================================================
# These test individual components in isolation so can exercise all edge cases while still
# performing well.
# ================================================================================================


class Describe_chunk_by_title:
    """Unit-test suite for `unstructured.chunking.title.chunk_by_title()` function."""

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"include_orig_elements": True}, True),
            ({"include_orig_elements": False}, False),
            ({"include_orig_elements": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_include_orig_elements_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_by_title_: Mock
    ):
        # -- this line would raise if "include_orig_elements" was not an available parameter on
        # -- `chunk_by_title()`.
        chunk_by_title([], **kwargs)

        _, opts = _chunk_by_title_.call_args.args
        assert opts.include_orig_elements is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"repeat_table_headers": True}, True),
            ({"repeat_table_headers": False}, False),
            ({"repeat_table_headers": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_repeat_table_headers_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_by_title_: Mock
    ):
        # -- this line would raise if "repeat_table_headers" was not an available parameter on
        # -- `chunk_by_title()`.
        chunk_by_title([], **kwargs)

        _, opts = _chunk_by_title_.call_args.args
        assert opts.repeat_table_headers is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"skip_table_chunking": True}, True),
            ({"skip_table_chunking": False}, False),
            ({"skip_table_chunking": None}, False),
            ({}, False),
        ],
    )
    def it_supports_the_skip_table_chunking_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_by_title_: Mock
    ):
        chunk_by_title([], **kwargs)

        _, opts = _chunk_by_title_.call_args.args
        assert opts.skip_table_chunking is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"isolate_table": True}, True),
            ({"isolate_table": False}, False),
            ({"isolate_table": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_isolate_table_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_by_title_: Mock
    ):
        chunk_by_title([], **kwargs)

        _, opts = _chunk_by_title_.call_args.args
        assert opts.isolate_table is expected_value

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def _chunk_by_title_(self, request: FixtureRequest):
        return function_mock(request, "unstructured.chunking.title._chunk_by_title")


class Describe_ByTitleChunkingOptions:
    """Unit-test suite for `unstructured.chunking.title._ByTitleChunkingOptions` objects."""

    @pytest.mark.parametrize("n_chars", [-1, -42])
    def it_rejects_combine_text_under_n_chars_for_n_less_than_zero(self, n_chars: int):
        with pytest.raises(
            ValueError,
            match=f"'combine_text_under_n_chars' argument must be >= 0, got {n_chars}",
        ):
            _ByTitleChunkingOptions.new(combine_text_under_n_chars=n_chars)

    def it_accepts_0_for_combine_text_under_n_chars_to_disable_chunk_combining(self):
        """Specifying `combine_text_under_n_chars=0` is how a caller disables chunk-combining."""
        opts = _ByTitleChunkingOptions(combine_text_under_n_chars=0)
        assert opts.combine_text_under_n_chars == 0

    def it_does_not_complain_when_specifying_combine_text_under_n_chars_by_itself(self):
        """Caller can specify `combine_text_under_n_chars` arg without specifying other options."""
        try:
            opts = _ByTitleChunkingOptions(combine_text_under_n_chars=50)
        except ValueError:
            pytest.fail("did not accept `combine_text_under_n_chars` as option by itself")

        assert opts.combine_text_under_n_chars == 50

    @pytest.mark.parametrize(
        ("combine_text_under_n_chars", "max_characters", "expected_hard_max"),
        [(600, None, 500), (600, 450, 450)],
    )
    def it_rejects_combine_text_under_n_chars_greater_than_maxchars(
        self, combine_text_under_n_chars: int, max_characters: Optional[int], expected_hard_max: int
    ):
        """`combine_text_under_n_chars` > `max_characters` can produce behavior confusing to users.

        The behavior is no different from `combine_text_under_n_chars == max_characters`, but if
        `max_characters` is left to default (500) and `combine_text_under_n_chars` is set to a
        larger number like 1500 then it can look like chunk-combining isn't working.
        """
        with pytest.raises(
            ValueError,
            match=(
                "'combine_text_under_n_chars' argument must not exceed `max_characters` value,"
                f" got {combine_text_under_n_chars} > {expected_hard_max}"
            ),
        ):
            _ByTitleChunkingOptions.new(
                max_characters=max_characters, combine_text_under_n_chars=combine_text_under_n_chars
            )

    def it_does_not_complain_when_specifying_new_after_n_chars_by_itself(self):
        """Caller can specify `new_after_n_chars` arg without specifying any other options."""
        try:
            opts = _ByTitleChunkingOptions.new(new_after_n_chars=200)
        except ValueError:
            pytest.fail("did not accept `new_after_n_chars` as option by itself")

        assert opts.soft_max == 200

    @pytest.mark.parametrize(
        ("multipage_sections", "expected_value"),
        [(True, True), (False, False), (None, CHUNK_MULTI_PAGE_DEFAULT)],
    )
    def it_knows_whether_to_break_chunks_on_page_boundaries(
        self, multipage_sections: bool, expected_value: bool
    ):
        opts = _ByTitleChunkingOptions(multipage_sections=multipage_sections)
        assert opts.multipage_sections is expected_value


# ================================================================================================
# TOKEN-BASED CHUNKING INTEGRATION TESTS
# ================================================================================================


class DescribeTokenBasedChunking:
    """Integration tests for token-based chunking with chunk_by_title()."""

    @pytest.fixture
    def _tiktoken_installed(self):
        """Skip test if tiktoken is not installed."""
        pytest.importorskip("tiktoken")

    def it_chunks_elements_by_token_count(self, _tiktoken_installed: None):
        """Test that chunk_by_title works with max_tokens parameter and respects token limits."""
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        elements: list[Element] = [
            Title("Introduction"),
            Text("This is a test document with some text content."),
            Text("Here is more content that should be chunked appropriately."),
        ]

        chunks = chunk_by_title(
            elements,
            max_tokens=20,
            tokenizer="cl100k_base",
            combine_text_under_n_chars=0,
        )

        # -- verify chunks were created --
        assert len(chunks) >= 1
        assert all(isinstance(chunk, (CompositeElement, Table, TableChunk)) for chunk in chunks)

        # -- verify each chunk respects the token limit --
        for chunk in chunks:
            token_count = len(enc.encode(chunk.text))
            assert token_count <= 20, f"Chunk exceeded token limit: {token_count} tokens"

        # -- verify the first chunk contains expected content --
        assert "Introduction" in chunks[0].text

    def it_respects_new_after_n_tokens_soft_limit(self, _tiktoken_installed: None):
        """Test that new_after_n_tokens creates smaller chunks with correct content."""
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        elements: list[Element] = [
            Title("Section 1"),
            Text("Some text for section one."),
            Text("More text for section one."),
            Title("Section 2"),
            Text("Text for section two."),
        ]

        # -- with a low soft limit, each section should become its own chunk --
        chunks = chunk_by_title(
            elements,
            max_tokens=100,
            new_after_n_tokens=10,
            tokenizer="cl100k_base",
            combine_text_under_n_chars=0,
        )

        # -- verify we get multiple chunks --
        assert len(chunks) >= 2

        # -- verify each chunk respects the hard limit --
        for chunk in chunks:
            token_count = len(enc.encode(chunk.text))
            assert token_count <= 100, f"Chunk exceeded token limit: {token_count} tokens"

        # -- verify content is distributed across chunks --
        all_text = " ".join(chunk.text for chunk in chunks)
        assert "Section 1" in all_text
        assert "Section 2" in all_text

    def it_rejects_max_tokens_and_max_characters_together(self, _tiktoken_installed: None):
        """Test that specifying both max_tokens and max_characters raises ValueError."""
        elements: list[Element] = [Text("Some text")]

        with pytest.raises(ValueError, match="mutually exclusive"):
            chunk_by_title(
                elements,
                max_tokens=100,
                max_characters=500,
                tokenizer="cl100k_base",
            )

    def it_rejects_max_tokens_without_tokenizer(self, _tiktoken_installed: None):
        """Test that max_tokens requires tokenizer to be specified."""
        elements: list[Element] = [Text("Some text")]

        with pytest.raises(ValueError, match="'tokenizer' is required"):
            chunk_by_title(elements, max_tokens=100)

    def it_accepts_model_name_as_tokenizer(self, _tiktoken_installed: None):
        """Test that model names like 'gpt-4' work as tokenizer."""
        import tiktoken

        # -- gpt-4 uses cl100k_base encoding --
        enc = tiktoken.encoding_for_model("gpt-4")
        elements: list[Element] = [
            Title("Test"),
            Text("Some test content."),
        ]

        chunks = chunk_by_title(
            elements,
            max_tokens=50,
            tokenizer="gpt-4",
            combine_text_under_n_chars=0,
        )

        assert len(chunks) >= 1

        # -- verify token counts are within limit --
        for chunk in chunks:
            token_count = len(enc.encode(chunk.text))
            assert token_count <= 50, f"Chunk exceeded token limit: {token_count} tokens"

        # -- verify content --
        assert chunks[0].text == "Test\n\nSome test content."

    def it_splits_oversized_element_respecting_token_limit(self, _tiktoken_installed: None):
        """Test that oversized elements are split correctly by token count."""
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        # -- create a text that will definitely need to be split (>10 tokens) --
        long_text = "The quick brown fox jumps over the lazy dog. " * 10
        elements: list[Element] = [Text(long_text)]

        chunks = chunk_by_title(
            elements,
            max_tokens=15,
            tokenizer="cl100k_base",
            combine_text_under_n_chars=0,
        )

        # -- should produce multiple chunks --
        assert len(chunks) > 1

        # -- each chunk should respect the token limit --
        for chunk in chunks:
            token_count = len(enc.encode(chunk.text))
            assert token_count <= 15, f"Chunk exceeded token limit: {token_count} tokens"

    def it_applies_token_based_overlap_in_split_chunks(self, _tiktoken_installed: None):
        """Test that overlap in token mode is measured in tokens, not characters."""
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        # -- create text that will be split into multiple chunks --
        long_text = "Apple banana cherry date elderberry fig grape honeydew. " * 5
        elements: list[Element] = [Text(long_text)]

        chunks = chunk_by_title(
            elements,
            max_tokens=12,
            tokenizer="cl100k_base",
            overlap=3,  # 3 tokens of overlap
            combine_text_under_n_chars=0,
        )

        # -- should produce multiple chunks --
        assert len(chunks) >= 2

        # -- verify overlap: second chunk should start with tokens from end of first --
        if len(chunks) >= 2:
            # -- the overlap tail from chunk 0 should appear at start of chunk 1 --
            first_chunk_text = chunks[0].text
            second_chunk_text = chunks[1].text

            # -- the overlap should be approximately 3 tokens worth of text --
            # -- verify second chunk starts with content from end of first chunk --
            # -- (the overlap mechanism prepends tail to remainder) --
            assert len(second_chunk_text) > 0
            # -- verify some content from first chunk appears at start of second --
            first_chunk_words = first_chunk_text.split()
            assert any(word in second_chunk_text for word in first_chunk_words[-3:])
            # -- verify each chunk respects limits --
            for chunk in chunks:
                token_count = len(enc.encode(chunk.text))
                assert token_count <= 12, f"Chunk exceeded token limit: {token_count} tokens"

    def it_fills_the_token_budget_when_combining_short_sections(self, word_token_counter_: Mock):
        """Short sections combine up to `max_tokens`, like `chunk_elements()` does.

        `combine_text_under_n_chars` defaults to `max_tokens` in token mode, so a section had to
        be under that many *tokens* to be combined. Measuring it in characters instead put every
        section over the threshold and suppressed combining altogether, leaving one chunk per
        section at a fraction of the requested chunk size.
        """
        elements: list[Element] = []
        for idx in range(12):
            # -- each section is 2 + 8 == 10 tokens, a sixth of the budget --
            elements.append(Title(f"Section {idx}"))
            elements.append(Text("alpha beta gamma delta epsilon zeta seven eight"))

        chunks = chunk_by_title(elements, max_tokens=60, tokenizer="cl100k_base")

        assert [len(chunk.text.split()) for chunk in chunks] == [60, 60]
        # -- and the section boundaries cost nothing relative to ignoring them entirely --
        assert [chunk.text for chunk in chunks] == [
            chunk.text for chunk in chunk_elements(elements, max_tokens=60, tokenizer="cl100k_base")
        ]

    def it_still_measures_the_combine_threshold_in_characters_in_character_mode(self):
        """Character mode is unaffected: `combine_text_under_n_chars` stays a character count."""
        elements: list[Element] = [
            Title("Alpha"),
            Text("one two three four five"),  # -- 5 tokens but 23 characters --
            Title("Bravo"),
            Text("six seven eight nine ten"),
        ]

        chunks = chunk_by_title(elements, max_characters=200, combine_text_under_n_chars=20)

        # -- 29 characters is over the 20-character threshold, so no combining --
        assert [chunk.text for chunk in chunks] == [
            "Alpha\n\none two three four five",
            "Bravo\n\nsix seven eight nine ten",
        ]


# ================================================================================================
# `include_section_title`
# ================================================================================================


def _section_titles(chunks: list[Element]) -> list[tuple[str, Optional[str]]]:
    return [(chunk.text, chunk.metadata.section_title) for chunk in chunks]


def test_chunk_by_title_records_the_section_title_of_every_chunk_of_a_section():
    elements: list[Element] = [
        Text("Before."),
        Title("Refund  policy"),
        Text("Refunds take five days."),
        Text("Send the form by post."),
        Table("Fee 3"),
        Title("Shipping"),
        Text("We ship on Mondays."),
    ]
    opts: dict[str, Any] = {"max_characters": 40, "combine_text_under_n_chars": 0}

    chunks = chunk_by_title(elements, include_section_title=True, **opts)

    assert _section_titles(chunks) == [
        ("Before.", None),
        ("Refund policy\n\nRefunds take five days.", "Refund policy"),
        ("Send the form by post.", "Refund policy"),
        ("Fee 3", "Refund policy"),
        ("Shipping\n\nWe ship on Mondays.", "Shipping"),
    ]
    # -- the option is off by default and does not change the chunks themselves --
    without_titles = chunk_by_title(elements, **opts)
    assert [c.text for c in without_titles] == [c.text for c in chunks]
    assert all("section_title" not in c.metadata.to_dict() for c in without_titles)


def test_chunk_by_title_records_the_section_title_on_each_part_of_a_split_element():
    elements: list[Element] = [Title("Terms"), Text("lorem ipsum dolor " * 10)]

    chunks = chunk_by_title(elements, include_section_title=True, max_characters=50)

    assert len(chunks) > 3
    assert {chunk.metadata.section_title for chunk in chunks} == {"Terms"}


def test_chunk_by_title_records_only_the_start_of_a_very_long_section_title():
    title = "x" * SECTION_TITLE_MAX_CHARS
    elements: list[Element] = [Title(title + "y"), Text("lorem ipsum dolor " * 10)]

    chunks = chunk_by_title(elements, include_section_title=True, max_characters=100)

    assert len(chunks) > 3
    assert {chunk.metadata.section_title for chunk in chunks} == {title}
    # -- the text of the chunks still has the whole title --
    assert title + "y" in "".join(chunk.text for chunk in chunks)


def test_chunk_by_title_does_not_end_a_cut_section_title_with_a_space():
    word = "x" * (SECTION_TITLE_MAX_CHARS - 1)

    chunks = chunk_by_title([Title(f"{word} y")], include_section_title=True)

    assert [chunk.metadata.section_title for chunk in chunks] == [word]


def test_chunk_by_title_records_the_section_title_of_textless_elements_it_returns():
    """An image without text next to a table produces no chunk, so it is returned as it is."""
    image = Image("")
    elements: list[Element] = [
        Title("Costs"),
        Text("Costs fell."),
        Table("Fee 3"),
        image,
        Table("Fee 4"),
        Title("Sales"),
        Text("Sales grew."),
    ]

    chunks = chunk_by_title(elements, include_section_title=True, skip_element_types=["Image"])
    default = chunk_by_title(elements, include_section_title=True, skip_element_types=["Header"])

    expected = [
        ("Costs\n\nCosts fell.", "Costs"),
        ("Fee 3", "Costs"),
        ("", "Costs"),
        ("Fee 4", "Costs"),
        ("Sales\n\nSales grew.", "Sales"),
    ]
    assert _section_titles(chunks) == expected
    assert _section_titles(default) == expected
    # -- the caller's element is not changed --
    assert image.metadata.section_title is None


def test_chunk_by_title_records_the_first_section_title_of_a_combined_chunk():
    elements: list[Element] = [
        Title("One"),
        Text("Alpha."),
        Title("Two"),
        Text("Beta."),
        Title("Three"),
        Text("Gamma."),
    ]

    chunks = chunk_by_title(elements, include_section_title=True, max_characters=30)

    assert _section_titles(chunks) == [
        ("One\n\nAlpha.\n\nTwo\n\nBeta.", "One"),
        ("Three\n\nGamma.", "Three"),
    ]


def test_chunk_by_title_ignores_a_leading_page_break_when_recording_the_section_title():
    elements: list[Element] = [
        Title("One"),
        Table("Fee 3"),
        PageBreak(""),
        Title("Two"),
        Text("B."),
    ]

    chunks = chunk_by_title(elements, include_section_title=True)

    # -- the page-break is in the last chunk, but "Two" is still its first text --
    assert [type(e) for e in chunks[-1].metadata.orig_elements or []] == [PageBreak, Title, Text]
    assert _section_titles(chunks) == [
        ("One", "One"),
        ("Fee 3", "One"),
        ("Two\n\nB.", "Two"),
    ]


@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunk_by_title_does_not_carry_a_section_title_into_another_source_document(
    include_orig_elements: bool,
):
    body = ElementMetadata(filename="message.eml")
    image = ElementMetadata(filename="logo.png", attached_to_filename="message.eml")
    report = ElementMetadata(filename="report.txt", attached_to_filename="message.eml")
    elements: list[Element] = [
        Title("Agenda", metadata=body),
        Text("See the attached report.", metadata=body),
        Image("", metadata=image),
        Text("Sales grew.", metadata=report),
        Title("Costs", metadata=report),
        Text("Costs fell.", metadata=report),
    ]

    chunks = chunk_by_title(
        elements,
        combine_text_under_n_chars=0,
        include_orig_elements=include_orig_elements,
        include_section_title=True,
    )

    assert _section_titles(chunks) == [
        ("Agenda\n\nSee the attached report.", "Agenda"),
        ("Sales grew.", None),
        ("Costs\n\nCosts fell.", "Costs"),
    ]


@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunk_by_title_keeps_the_section_title_after_an_image_in_an_attachment(
    include_orig_elements: bool,
):
    elements: list[Element] = [Title("Costs"), Text("Costs fell."), Image(""), Text("Sales grew.")]
    attachment_id = new_attachment_id()
    for element in elements:
        mark_as_attachment_element(element, attachment_id)

    chunks = chunk_by_title(
        elements,
        include_orig_elements=include_orig_elements,
        include_section_title=True,
        max_characters=20,
    )

    assert _section_titles(chunks) == [
        ("Costs\n\nCosts fell.", "Costs"),
        ("Sales grew.", "Costs"),
    ]


def test_chunk_by_title_resets_the_section_title_when_a_skipped_element_starts_a_document():
    first, second = ElementMetadata(filename="a.txt"), ElementMetadata(filename="b.txt")
    elements: list[Element] = [
        Title("Agenda", metadata=first),
        Table("Fee 3", metadata=second),
        Text("Sales grew.", metadata=second),
    ]

    chunks = chunk_by_title(elements, include_section_title=True, skip_element_types=["Table"])

    assert _section_titles(chunks) == [("Agenda", "Agenda"), ("Fee 3", None), ("Sales grew.", None)]


@pytest.mark.parametrize("skip_element_types", [None, ["Table"]])
@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunk_by_title_resets_the_section_title_after_an_attachment_without_text(
    include_orig_elements: bool, skip_element_types: Optional[list[str]]
):
    """Two messages read without a filename, the first with an image attached."""
    image = Image("")
    mark_as_attachment_element(image, new_attachment_id())
    elements: list[Element] = [Title("Agenda"), Table("a 1"), image, Table("b 2"), Text("Hi Ann.")]

    chunks = chunk_by_title(
        elements,
        include_orig_elements=include_orig_elements,
        include_section_title=True,
        skip_element_types=skip_element_types,
    )

    assert [title for title in _section_titles(chunks) if title[0]] == [
        ("Agenda", "Agenda"),
        ("a 1", "Agenda"),
        ("b 2", None),
        ("Hi Ann.", None),
    ]


@pytest.mark.parametrize(
    "opts", [{"skip_element_types": ["Title", "Table"]}, {"skip_table_chunking": True}]
)
def test_chunk_by_title_records_the_section_title_around_and_on_passed_through_elements(
    opts: dict[str, Any],
):
    table = Table("Fee 3")
    elements: list[Element] = [Title("Refunds"), Text("Five days."), table, Text("By post.")]

    chunks = chunk_by_title(
        elements, include_section_title=True, combine_text_under_n_chars=0, **opts
    )

    assert "Fee 3" in [chunk.text for chunk in chunks]
    assert {chunk.metadata.section_title for chunk in chunks} == {"Refunds"}
    # -- the caller's element is not changed --
    assert table.metadata.section_title is None


def test_section_title_is_available_when_partitioning_and_survives_serialization():
    elements = partition_html(
        text=f"<h1>Refunds</h1><p>{'Refunds take five days. ' * 10}</p>",
        chunking_strategy="by_title",
        include_section_title=True,
        max_characters=100,
    )

    restored = elements_from_json(text=elements_to_json(elements))

    assert len(restored) > 2
    assert {e.metadata.section_title for e in restored} == {"Refunds"}


# ================================================================================================
# `combine_text_under_n_chars` IS CAPPED AT `new_after_n_chars`
# ================================================================================================


def test_chunk_by_title_caps_combine_text_under_n_chars_at_new_after_n_chars():
    """`combine_text_under_n_chars` is reduced to `new_after_n_chars` when it exceeds it.

    The soft-max is the ceiling on how much text a caller wants combined, so asking to combine
    up to a larger value than `new_after_n_chars` must not combine more, and the default (which
    is `max_characters`) must behave like `combine_text_under_n_chars == new_after_n_chars`.

    Before the cap was applied, `combine_text_under_n_chars` was used exactly as specified, so
    these four undersized sections were merged into a single 354-character chunk -- more than
    three times the 100-character soft-max the caller asked for.
    """

    def elements() -> list[Element]:
        # -- four sections, each well under `new_after_n_chars=100` --
        return [
            element
            for idx in range(1, 5)
            for element in (
                Title(f"Section {idx} heading"),
                Text("Body text of section " + "word " * 10),
            )
        ]

    capped_chunks = chunk_by_title(
        elements(), max_characters=500, new_after_n_chars=100, combine_text_under_n_chars=400
    )
    soft_max_chunks = chunk_by_title(
        elements(), max_characters=500, new_after_n_chars=100, combine_text_under_n_chars=100
    )

    assert len(soft_max_chunks) == 2
    assert [chunk.text for chunk in capped_chunks] == [chunk.text for chunk in soft_max_chunks]
