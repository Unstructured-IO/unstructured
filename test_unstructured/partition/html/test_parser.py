# pyright: reportPrivateUsage=false
# pyright: reportUnknownArgumentType=false

"""Test suite for `unstructured.partition.html.parser` module."""

from __future__ import annotations

import sys
from collections import deque
from typing import Any

import pytest
from lxml import etree

from unstructured.documents.elements import (
    Address,
    CodeSnippet,
    Element,
    Image,
    ListItem,
    NarrativeText,
    Table,
    Text,
    Title,
)
from unstructured.partition.html.parser import (
    Annotation,
    DefaultElement,
    Flow,
    ListItemBlock,
    Math,
    Phrasing,
    RemovedPhrasing,
    TextSegment,
    _consolidate_annotations,
    _ElementAccumulator,
    _normalize_text,
    _PhraseAccumulator,
    _PreElementAccumulator,
    html_parser,
    iter_elements_with_list_item_depths,
)

# -- MODULE-LEVEL FUNCTIONS ----------------------------------------------------------------------

# -- _consolidate_annotations() ------------------


def it_consolidates_annotations_from_multiple_text_segments():
    annotations = [
        {
            "link_texts": "Ford Prefect",
            "link_url": "https://wikipedia/Ford_Prefect",
            "emphasized_text_contents": "Ford Prefect",
            "emphasized_text_tags": "b",
        },
        {
            "emphasized_text_contents": "alien encounter",
            "emphasized_text_tags": "bi",
        },
    ]

    annotations = _consolidate_annotations(annotations)

    assert annotations == {
        # -- each distinct key gets a list of values --
        "emphasized_text_contents": ["Ford Prefect", "alien encounter"],
        "emphasized_text_tags": ["b", "bi"],
        # -- even when there is only one value --
        "link_texts": ["Ford Prefect"],
        "link_url": ["https://wikipedia/Ford_Prefect"],
    }
    # -- and the annotations mapping is immutable --
    with pytest.raises(TypeError, match="object does not support item assignment"):
        annotations["new_key"] = "foobar"  # pyright: ignore[reportIndexIssue]
    # -- (but not its list values unfortunately) --
    annotations["emphasized_text_tags"].append("xyz")
    assert annotations["emphasized_text_tags"] == ["b", "bi", "xyz"]


# -- _normalize_text() ---------------------------


@pytest.mark.parametrize(
    ("text", "expected_value"),
    [
        # -- already normalized text is left unchanged --
        ("iterators allow", "iterators allow"),
        # -- newlines are treated as whitespace --
        ("algorithm\nto   be", "algorithm to be"),
        ("  separated\n  from  ", "separated from"),
        ("\n container\n details\n ", "container details"),
        (
            "\n  iterators  allow \n algorithm to be   \nexpressed  without container  \nnoise",
            "iterators allow algorithm to be expressed without container noise",
        ),
    ],
)
def test_normalize_text_produces_normalized_text(text: str, expected_value: str):
    assert _normalize_text(text) == expected_value


# -- iter_elements_with_list_item_depths() ------


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ul><li>item</li></ul>", [("item", 1)]),
        (
            "<ul><li>a<ul><li>b<ul><li>c</li></ul></li></ul></li></ul>",
            [("a", 1), ("b", 2), ("c", 3)],
        ),
        # -- a list nested in an item with no text, or in a definition term, is not nested in a
        # -- list item --
        ("<ul><li><ul><li>x</li></ul></li></ul>", [("x", 1)]),
        (
            "<ul><li><ul><li><ul><li>x<ul><li>y</li></ul></li></ul></li></ul></li></ul>",
            [("x", 1), ("y", 2)],
        ),
        ("<dl><dt><ul><li>x</li></ul></dt><dd>definition</dd></dl>", [("x", 1), ("definition", 1)]),
        ("<ul><li>a<dl><dd>b</dd></dl></li></ul>", [("a", 1), ("b", 2)]),
        ("<menu><li>a<menu><li>b</li></menu></li></menu>", [("a", 1), ("b", 2)]),
        # -- bulleted text is a list item at depth 1 outside a list item, and is nested in one --
        (
            "<p>• bulleted</p><ul><li>a<p>• bulleted</p></li></ul>",
            [("bulleted", 1), ("a", 1), ("bulleted", 2)],
        ),
        (
            '<ul><li>a<ul><li><img src="i.png" alt=""><p>• b</p>'
            "<ul><li>c</li></ul></li></ul></li></ul>",
            [("a", 1), ("", None), ("b", 2), ("c", 3)],
        ),
        ("<p>• a</p><ul><li>b</li></ul>", [("a", 1), ("b", 1)]),
        # -- a list item formed after an image contains the list nested after it --
        (
            '<ul><li><img src="i.png" alt="">• own<ul><li>nested</li></ul></li></ul>',
            [("", None), ("own", 1), ("nested", 2)],
        ),
        # -- a list after a heading in a list item is left to the hierarchy rules --
        (
            "<ul><li>a<h2>heading</h2><ul><li>b</li></ul></li></ul>",
            [("a", 1), ("heading", 1), ("b", 1)],
        ),
    ],
)
def test_iter_elements_with_list_item_depths_sets_depth_from_the_containing_list_items(
    html: str, expected: list[tuple[str, int | None]]
):
    root = etree.fromstring(html, html_parser)

    elements = list(iter_elements_with_list_item_depths(root.find("body").iter_elements()))

    assert [(e.text, e.metadata.category_depth) for e in elements] == expected


# -- PHRASING ACCUMULATORS -----------------------------------------------------------------------


class Describe_PhraseAccumulator:
    """Isolated unit-test suite for `unstructured.partition.html.parser._PhraseAccumulator`."""

    def it_is_empty_on_construction(self):
        accum = _PhraseAccumulator()

        phrase_iter = accum.flush()

        with pytest.raises(StopIteration):
            next(phrase_iter)

    # -- .add() -----------------------------------------------------------

    def it_accumulates_text_segments(self):
        accum = _PhraseAccumulator()

        accum.add(TextSegment("Ford... you're turning ", {}))
        accum.add(TextSegment("into a penguin.", {}))
        phrase_iter = accum.flush()

        phrase = next(phrase_iter)
        assert phrase == (
            TextSegment("Ford... you're turning ", {}),
            TextSegment("into a penguin.", {}),
        )

        with pytest.raises(StopIteration):
            next(phrase_iter)

    # -- .flush() ---------------------------------------------------------

    def it_generates_zero_phrases_on_flush_when_empty(self):
        accum = _PhraseAccumulator()

        phrase_iter = accum.flush()

        with pytest.raises(StopIteration):
            next(phrase_iter)


class Describe_ElementAccumulator:
    """Isolated unit-test suite for `unstructured.partition.html.parser._ElementAccumulator`."""

    def it_is_empty_on_construction(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)

        element_iter = accum.flush(None)

        with pytest.raises(StopIteration):
            next(element_iter)

    # -- .add() -----------------------------------------------------------

    def it_accumulates_text_segments(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)

        accum.add(TextSegment("Ford... you're turning ", {}))
        accum.add(TextSegment("into a penguin.", {}))
        element_iter = accum.flush(None)

        element = next(element_iter)
        assert element == NarrativeText("Ford... you're turning into a penguin.")

        with pytest.raises(StopIteration):
            next(element_iter)

    # -- .flush() ---------------------------------------------------------

    def it_generates_zero_elements_when_empty(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)

        element_iter = accum.flush(None)

        with pytest.raises(StopIteration):
            next(element_iter)

    def and_it_generates_zero_elements_when_all_its_text_segments_are_whitespace_only(
        self, html_element: etree.ElementBase
    ):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment(" \n   \t \n", {}))
        accum.add(TextSegment("   \n", {}))

        with pytest.raises(StopIteration):
            next(accum.flush(None))

    def and_it_generates_zero_elements_when_there_is_only_one_non_whitespace_character(
        self, html_element: etree.ElementBase
    ):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment(" \n   \t \n", {}))
        accum.add(TextSegment(" X \n", {}))

        with pytest.raises(StopIteration):
            next(accum.flush(None))

    def it_normalizes_the_text_of_its_text_segments_on_flush(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment(" \n  Ford...   you're \t turning\n", {}))
        accum.add(TextSegment("into a   penguin.\n", {}))

        (element,) = accum.flush(None)

        assert element.text == "Ford... you're turning into a penguin."

    def it_creates_a_document_element_of_the_specified_type(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment("Ford... you're turning into a penguin.", {}))

        (element,) = accum.flush(ListItem)

        assert element == ListItem("Ford... you're turning into a penguin.")

    def but_it_derives_the_element_type_from_the_text_when_none_is_specified(
        self, html_element: etree.ElementBase
    ):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment("Ford... you're turning into a penguin.", {}))

        (element,) = accum.flush(None)

        assert element == NarrativeText("Ford... you're turning into a penguin.")

    def it_removes_an_explicit_leading_bullet_character_from_a_list_item(
        self, html_element: etree.ElementBase
    ):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment("* turning into a penguin", {}))

        (element,) = accum.flush(None)

        assert element == ListItem("turning into a penguin")

    def it_applies_category_depth_metadata(self):
        html_element = etree.fromstring("<h3>About fish</h3>", html_parser).xpath(".//h3")[0]
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment("Thanks for all those!", {}))

        (element,) = accum.flush(Title)

        e = element.to_dict()
        e.pop("element_id")
        assert e == {
            "metadata": {"category_depth": 2},
            "text": "Thanks for all those!",
            "type": "Title",
        }

    def and_it_consolidates_annotations_into_metadata(self, html_element: etree.ElementBase):
        accum = _ElementAccumulator(html_element)
        accum.add(
            TextSegment(
                "\n    Ford...",
                {
                    "emphasized_text_contents": "Ford",
                    "emphasized_text_tags": "b",
                },
            )
        )
        accum.add(TextSegment(" you're turning into a ", {}))
        accum.add(
            TextSegment(
                "penguin",
                {
                    "emphasized_text_contents": "penguin",
                    "emphasized_text_tags": "i",
                },
            )
        )
        accum.add(TextSegment(".\n", {}))

        (element,) = accum.flush(NarrativeText)

        e = element.to_dict()
        e.pop("element_id")
        assert e == {
            "metadata": {
                "emphasized_text_contents": [
                    "Ford",
                    "penguin",
                ],
                "emphasized_text_tags": [
                    "b",
                    "i",
                ],
            },
            "text": "Ford... you're turning into a penguin.",
            "type": "NarrativeText",
        }

    # -- ._category_depth() -----------------------------------------------

    @pytest.mark.parametrize(
        ("html_text", "tag", "ElementCls", "expected_value"),
        [
            ("<p>Ford... you're turning into a penguin. Stop it.<p>", "p", Text, None),
            ("<p>* thanks for all the fish.</p>", "p", ListItem, 0),
            # -- an `<li>` outside any list is still a list item --
            ("<li>thanks for all the fish.</li>", "li", ListItem, 1),
            ("<ul><li>a<p>* thanks for all the fish.</p></li></ul>", "p", ListItem, 1),
            ("<ul><li>So long</li><li>and thanks for all the fish.</li></ul>", "li", ListItem, 1),
            ("<dl><dd>So long<ol><li>and thanks for the fish.</li></ol></ul>", "li", ListItem, 2),
            ("<p>Examples</p>", "p", Title, 0),
            ("<h1>Examples</h1>", "h1", Title, 0),
            ("<h2>Examples</h2>", "h2", Title, 1),
            ("<h3>Examples</h3>", "h3", Title, 2),
            ("<h4>Examples</h4>", "h4", Title, 3),
            ("<h5>Examples</h5>", "h5", Title, 4),
            ("<h6>Examples</h6>", "h6", Title, 5),
        ],
    )
    def it_computes_the_category_depth_to_help(
        self, html_text: str, tag: str, ElementCls: type[Element], expected_value: int | None
    ):
        e = etree.fromstring(html_text, html_parser).xpath(f".//{tag}")[0]
        accum = _ElementAccumulator(e)
        assert accum._category_depth(ElementCls) == expected_value

    # -- ._normalized_text ------------------------------------------------

    def it_computes_the_normalized_text_of_its_text_segments_to_help(
        self, html_element: etree.ElementBase
    ):
        accum = _ElementAccumulator(html_element)
        accum.add(TextSegment(" \n  Ford...   you're \t turning\n", {}))
        accum.add(TextSegment("into a   penguin.\n", {}))

        assert accum._normalized_text == "Ford... you're turning into a penguin."

    # -- page_number --------------------------------------------------------

    def it_includes_page_number_in_metadata_when_ancestor_has_data_page_number(self):
        html = '<div data-page-number="2"><p>text</p></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        accum = _ElementAccumulator(p)
        accum.add(TextSegment("Ford... you're turning into a penguin.", {}))

        (element,) = accum.flush(None)

        assert element.metadata.page_number == 2

    def it_leaves_page_number_None_when_no_data_page_number_in_tree(self):
        p = etree.fromstring("<p/>", html_parser).xpath(".//p")[0]
        accum = _ElementAccumulator(p)
        accum.add(TextSegment("Ford... you're turning into a penguin.", {}))

        (element,) = accum.flush(None)

        assert element.metadata.page_number is None

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def html_element(self) -> etree.ElementBase:
        return etree.fromstring("<p/>", html_parser).xpath(".//p")[0]


class Describe_PreElementAccumulator:
    """Isolated unit-test suite for `unstructured.partition.html.parser._PreElementAccumulator`."""

    def it_computes_the_normalized_text_of_its_text_segments_to_help(self):
        html_element = etree.fromstring("<p/>", html_parser).xpath(".//p")[0]
        accum = _PreElementAccumulator(html_element)
        accum.add(TextSegment("\n\n", {}))
        accum.add(TextSegment("    The panel lit up\n", {}))
        accum.add(TextSegment("    with the words 'Please do not press\n", {}))
        accum.add(TextSegment("    this button again'\n\n", {}))

        # -- note single leading and trailing newline stripped --
        assert accum._normalized_text == (
            "\n"
            "    The panel lit up\n"
            "    with the words 'Please do not press\n"
            "    this button again'\n"
        )


# -- FLOW (BLOCK-ITEM) ELEMENTS ------------------------------------------------------------------


class DescribeListItemBlock:
    @pytest.mark.parametrize("tag", ["p", "div", "blockquote"])
    @pytest.mark.parametrize("text", ["list item one.", "A", "* literal bullet"])
    def it_adopts_a_single_text_block(self, tag: str, text: str):
        root = etree.fromstring(f"<ul><li>\n<{tag}>{text}</{tag}>\n</li></ul>", html_parser)

        (element,) = root.find("body").iter_elements()

        assert element == ListItem(text)
        assert element.metadata.category_depth == 1

    def it_preserves_annotations_and_nested_list_depth(self):
        root = etree.fromstring(
            '<ul><li>outer<ul><li data-page-number="3"><p>'
            '<a href="https://example.com">link</a> <b>bold</b>'
            "</p></li></ul></li></ul>",
            html_parser,
        )

        outer, inner = root.find("body").iter_elements()

        assert outer == ListItem("outer")
        assert inner == ListItem("link bold")
        assert inner.metadata.category_depth == 2
        assert inner.metadata.page_number == 3
        assert inner.metadata.link_texts == ["link"]
        assert inner.metadata.link_urls == ["https://example.com"]
        assert inner.metadata.emphasized_text_contents == ["bold"]
        assert inner.metadata.emphasized_text_tags == ["b"]

    def it_preserves_child_page_number_and_following_text(self):
        root = etree.fromstring(
            '<ul data-page-number="2"><li><p data-page-number="3">'
            "first<br>second</p></li>following text</ul>",
            html_parser,
        )

        item, following = root.find("body").iter_elements()

        assert item == ListItem("first second")
        assert item.metadata.page_number == 3
        assert following.text == "following text"
        assert following.metadata.page_number == 2

    @pytest.mark.parametrize(
        "content",
        [
            "<span><p>first paragraph</p><p>second paragraph</p></span>",
            "<div><span><p>first paragraph</p><p>second paragraph</p></span></div>",
            "<ul><li>nested item</li></ul>",
            "<ul><li>nested item</li></ul><p>following paragraph</p>",
            "<pre>  code\n  block</pre>",
            "<pre>code</pre><p>following paragraph</p>",
            "<h2>heading text</h2>",
            "<h2>heading text</h2><p>following paragraph</p>",
            "<table><tr><td>cell text</td></tr></table>",
            "<table><tr><td>cell text</td></tr></table><p>following paragraph</p>",
            '<img src="https://example.com/image.png" alt="picture">',
            '<img src="https://example.com/image.png" alt="picture"><p>following paragraph</p>',
            '<div><img src="https://example.com/image.png" alt="picture"></div><p>following</p>',
            "<div><h2>heading text</h2><p>inside wrapper</p></div><p>following paragraph</p>",
            "<div><span><p>inside span</p></span></div><p>following paragraph</p>",
            '<div><span><p></p></span><math alttext="x+y"></math></div><p>following paragraph</p>',
            '<img src=""><p>following paragraph</p>',
            "<ul></ul><p>following paragraph</p>",
            "<figure>ignored text</figure>",
            "<p> </p>",
            "plain list item",
        ],
    )
    def it_retains_normal_traversal_for_other_content(self, content: str):
        root = etree.fromstring(f"<ul><li>{content}</li></ul>", html_parser)
        li = root.xpath(".//li")[0]

        actual = list(li.iter_elements())
        expected = list(Flow.iter_elements(li))

        assert actual == expected
        assert [e.metadata.to_dict() for e in actual] == [e.metadata.to_dict() for e in expected]

    @pytest.mark.parametrize(
        ("content", "expected_item_text", "expected_child_texts"),
        [
            ("<p>lead</p><p>second</p>", "lead", ["second"]),
            ("<p>lead</p><p>second</p><p>third</p>", "lead", ["second", "third"]),
            ("lead<p>second</p>", "lead", ["second"]),
            ("<b>lead</b><p>second</p>", "lead", ["second"]),
            ("<p>lead</p>tail", "lead", ["tail"]),
            ("<p>lead</p>tail<p>second</p>", "lead", ["tail", "second"]),
            ("<div>lead</div><div>second</div>", "lead", ["second"]),
            ("<blockquote>lead</blockquote><p>second</p>", "lead", ["second"]),
            ("<div><p>lead</p><p>second</p></div>", "lead", ["second"]),
            (
                "<div><div><p>lead</p></div><p>second</p></div><p>third</p>",
                "lead",
                ["second", "third"],
            ),
            ("<div><p>lead</p>inner tail</div>outer tail", "lead", ["inner tail", "outer tail"]),
            ("<p> </p><p>lead</p><p>second</p>", "lead", ["second"]),
            ("<div> </div><p>lead</p><p>second</p>", "lead", ["second"]),
            ("<figure>ignored</figure><p>lead</p><p>second</p>", "lead", ["second"]),
            ("<figure>ignored</figure>lead<p>second</p>", "lead", ["second"]),
            ("<div><p> </p></div><p>lead</p><p>second</p>", "lead", ["second"]),
            ("<p><span> </span><br></p><p>lead</p><p>second</p>", "lead", ["second"]),
            ("<p>A</p><p>second</p>", "A", ["second"]),
            # -- a leading bullet is removed from text in a block, as by the normal traversal --
            ("<p>* lead</p><p>second</p>", "lead", ["second"]),
            ("<p>• lead</p><p>second</p>", "lead", ["second"]),
            ("<div></div>• lead<p>second</p>", "lead", ["second"]),
        ],
    )
    def it_emits_leading_text_as_list_item_and_links_the_other_blocks_to_it(
        self, content: str, expected_item_text: str, expected_child_texts: list[str]
    ):
        root = etree.fromstring(f"<ul><li>{content}</li></ul>", html_parser)

        item, *children = root.find("body").iter_elements()

        assert item == ListItem(expected_item_text)
        assert item.metadata.category_depth == 1
        assert item.metadata.parent_id is None
        assert [e.text for e in children] == expected_child_texts
        assert all(not isinstance(e, ListItem) for e in children)
        assert all(e.metadata.parent_id == item.id for e in children)

    def it_does_not_collapse_or_reclassify_continuation_blocks(self):
        root = etree.fromstring(
            "<ul><li><p>lead</p>"
            '<img src="https://example.com/image.png" alt="picture">'
            "<table><tr><td>cell text</td></tr></table>"
            "<pre>  code\n  block</pre>"
            "</li></ul>",
            html_parser,
        )

        item, image, table, code = root.find("body").iter_elements()

        assert item == ListItem("lead")
        assert image == Image("picture")
        assert image.metadata.image_url == "https://example.com/image.png"
        assert table == Table("cell text")
        assert table.metadata.text_as_html == "<table><tr><td>cell text</td></tr></table>"
        assert code == CodeSnippet("  code\n  block")
        assert [e.metadata.parent_id for e in (image, table, code)] == [item.id] * 3

    def it_keeps_a_literal_bullet_in_a_continuation_block_as_a_list_item(self):
        root = etree.fromstring("<ul><li><p>lead</p><p>* literal</p></li></ul>", html_parser)

        item, continuation = root.find("body").iter_elements()

        assert continuation == ListItem("literal")
        assert continuation.metadata.parent_id == item.id

    def it_links_each_block_to_the_list_item_that_contains_it(self):
        root = etree.fromstring(
            "<ul><li><p>outer</p>"
            "<ul><li><p>inner</p><p>inner continuation</p>"
            "<ul><li>innermost</li></ul></li></ul>"
            "<p>outer continuation</p></li>"
            "<li>next</li></ul>",
            html_parser,
        )

        outer, inner, inner_continuation, innermost, outer_continuation, next_item = root.find(
            "body"
        ).iter_elements()

        assert [e.metadata.category_depth for e in (outer, inner, innermost, next_item)] == [
            1,
            2,
            3,
            1,
        ]
        assert outer.metadata.parent_id is None
        assert inner.metadata.parent_id == outer.id
        assert inner_continuation.metadata.parent_id == inner.id
        assert innermost.metadata.parent_id == inner.id
        assert outer_continuation.metadata.parent_id == outer.id
        assert next_item.metadata.parent_id is None

    def it_leaves_a_heading_after_leading_text_and_its_section_to_the_hierarchy_rules(self):
        root = etree.fromstring(
            "<ul><li><p>lead</p><p>second</p><h2>heading</h2><p>section text</p></li></ul>",
            html_parser,
        )

        item, second, heading, section_text = root.find("body").iter_elements()

        assert item == ListItem("lead")
        assert second.metadata.parent_id == item.id
        assert heading == Title("heading")
        assert heading.metadata.parent_id is None
        assert section_text.metadata.parent_id is None

    def it_retains_annotations_on_the_leading_text_and_on_continuation_blocks(self):
        root = etree.fromstring(
            '<ul><li><p><a href="https://example.com/1">link</a> <b>bold</b></p>'
            '<p><a href="https://example.com/2">other</a> <i>italic</i></p></li></ul>',
            html_parser,
        )

        item, continuation = root.find("body").iter_elements()

        assert item == ListItem("link bold")
        assert item.metadata.link_urls == ["https://example.com/1"]
        assert item.metadata.emphasized_text_contents == ["bold"]
        assert item.metadata.emphasized_text_tags == ["b"]
        assert continuation.text == "other italic"
        assert continuation.metadata.link_urls == ["https://example.com/2"]
        assert continuation.metadata.emphasized_text_contents == ["italic"]
        assert continuation.metadata.emphasized_text_tags == ["i"]

    def it_records_the_page_number_of_each_block_when_an_item_crosses_a_page_boundary(self):
        root = etree.fromstring(
            '<ul data-page-number="1"><li><p data-page-number="2">lead</p>'
            '<p data-page-number="3">second</p></li></ul>',
            html_parser,
        )

        item, continuation = root.find("body").iter_elements()

        assert item.metadata.page_number == 2
        assert continuation.metadata.page_number == 3
        assert continuation.metadata.parent_id == item.id

    def it_does_not_link_text_following_the_list_to_the_last_item(self):
        root = etree.fromstring(
            "<div><ul><li><p>lead</p><p>second</p></li></ul>after list<p>following</p></div>",
            html_parser,
        )

        item, second, after_list, following = root.find("body").iter_elements()

        assert second.metadata.parent_id == item.id
        assert after_list.metadata.parent_id is None
        assert following.metadata.parent_id is None

    @pytest.mark.parametrize(
        "wrapper",
        [
            '<div><a href="#x"><p></p>KEEP THIS TEXT</a></div>',
            '<div><div><a href="#x"><p></p>KEEP THIS TEXT</a></div></div>',
        ],
    )
    def it_does_not_skip_a_wrapper_whose_only_text_follows_an_empty_block(self, wrapper: str):
        root = etree.fromstring(f"<ul><li>{wrapper}<p>Next text</p></li></ul>", html_parser)

        elements = list(root.find("body").iter_elements())

        assert [e.text for e in elements] == ["KEEP THIS TEXT", "Next text"]
        assert elements[0].metadata.link_texts == ["KEEP THIS TEXT"]
        assert elements[0].metadata.link_urls == ["#x"]

    def it_links_the_blocks_after_a_list_item_formed_after_an_image_to_that_list_item(self):
        root = etree.fromstring(
            '<ul><li><img src="https://example.com/i.png" alt="icon">• Own item.'
            "<p>Continuation.</p><ul><li>Nested item.</li></ul></li></ul>",
            html_parser,
        )

        image, item, continuation, nested = root.find("body").iter_elements()

        assert image.metadata.parent_id is None
        assert item == ListItem("Own item.")
        assert continuation.metadata.parent_id == item.id
        assert nested.metadata.parent_id == item.id

    @pytest.mark.parametrize("inner_item", ["• Inner item.", "<p>• Inner item.</p>"])
    def and_it_links_a_list_item_formed_after_an_image_to_the_list_item_containing_it(
        self, inner_item: str
    ):
        root = etree.fromstring(
            f'<ul><li>Outer item.<ul><li><img src="icon.png" alt="icon">{inner_item}'
            "<ul><li>Deep item.</li></ul></li></ul></li></ul>",
            html_parser,
        )

        outer, image, inner, deep = root.find("body").iter_elements()

        assert image.metadata.parent_id == outer.id
        assert inner.metadata.parent_id == outer.id
        assert deep.metadata.parent_id == inner.id

    @pytest.mark.parametrize(
        ("opening", "closing", "frames_per_level"),
        [
            ("<div>", "</div>", 1),
            ("<ul><li>text", "</li></ul>", 3),
            ("<ul><li>", "</li></ul>", 3),
            ("<ul><li><p>text</p>", "</li></ul>", 3),
            ("<ul><li><div><p>text</p>", "</div></li></ul>", 3),
            ('<ul><li><img src="i.png">', "</li></ul>", 3),
        ],
    )
    def it_adds_no_more_stack_frames_per_level_of_nesting_than_the_normal_traversal(
        self, monkeypatch: pytest.MonkeyPatch, opening: str, closing: str, frames_per_level: int
    ):
        # -- the normal traversal of a list adds three generators per level, `<ul>`, `<li>` and
        # -- the `<li>`'s blocks; more would reach Python's recursion limit at a shallower depth --
        flush = _ElementAccumulator.flush
        stack_depths: list[int] = []

        def recording_flush(self: _ElementAccumulator, ElementCls: type[Element] | None):
            for element in flush(self, ElementCls):
                if element.text == "leaf":
                    frame, stack_depth = sys._getframe(), 0
                    while frame:
                        frame, stack_depth = frame.f_back, stack_depth + 1
                    stack_depths.append(stack_depth)
                yield element

        monkeypatch.setattr(_ElementAccumulator, "flush", recording_flush)

        for levels in (10, 20):
            html = opening * levels + "<p>leaf</p>" + closing * levels
            list(etree.fromstring(html, html_parser).find("body").iter_elements())

        assert (stack_depths[1] - stack_depths[0]) / 10 == frames_per_level

    @pytest.mark.parametrize(
        ("content", "expected_text"),
        [
            # -- the normal traversal keeps the bullet of an item's own text and of a sole block --
            ("• own text", "• own text"),
            ("• own text<p>second</p>", "• own text"),
            ("<p>• sole block</p>", "• sole block"),
            ("<p><b>• sole block</b></p>", "• sole block"),
        ],
    )
    def it_keeps_the_bullet_where_the_normal_traversal_does(self, content: str, expected_text: str):
        root = etree.fromstring(f"<ul><li>{content}</li></ul>", html_parser)

        item = next(root.find("body").iter_elements())

        assert item == ListItem(expected_text)

    def it_drops_a_bullet_alone_as_the_normal_traversal_does(self):
        root = etree.fromstring("<ul><li><p>•</p><p>Second.</p></li></ul>", html_parser)

        (item,) = root.find("body").iter_elements()

        assert item == ListItem("Second.")

    @pytest.mark.parametrize(
        "nested_list",
        [
            "<dl><dt>• Inner term.</dt><dd>Definition.</dd></dl>",
            "<dl><dt><p>• Inner term.</p></dt></dl>",
            "<ul><p>• Inner term.</p></ul>",
        ],
    )
    def it_does_not_take_a_list_item_of_a_nested_list_as_its_own(self, nested_list: str):
        root = etree.fromstring(
            f"<ul><li>{nested_list}<p>Outer continuation.</p></li></ul>", html_parser
        )

        elements = list(root.find("body").iter_elements())

        assert elements[0] == ListItem("Inner term.")
        assert elements[-1].text == "Outer continuation."
        assert all(e.metadata.parent_id is None for e in elements)

    @pytest.mark.parametrize(
        "content",
        [
            # -- the same rule whether the item starts with its text or with something else --
            'First.<img src="i.png">• Second.<p>Continuation.</p>',
            '<img src="i.png">• First.<img src="i.png">• Second.<p>Continuation.</p>',
            '<img src="i.png"><p>• First.</p><p>• Second.</p><p>Continuation.</p>',
        ],
    )
    def it_links_everything_after_its_first_list_item_to_that_list_item(self, content: str):
        root = etree.fromstring(f"<ul><li>{content}</li></ul>", html_parser)

        elements = [e for e in root.find("body").iter_elements() if e.text]

        first, second, continuation = elements
        assert first == ListItem("First.")
        assert first.metadata.parent_id is None
        assert second == ListItem("Second.")
        assert second.metadata.parent_id == first.id
        assert continuation.metadata.parent_id == first.id

    def it_does_not_take_a_list_item_of_a_nested_item_as_its_own(self):
        root = etree.fromstring(
            '<ul><li><ul><li><img src="icon.png"><p>• Inner item.</p></li></ul>'
            "<p>Outer continuation.</p>"
            '<img src="icon.png"><p>• Outer item.</p><p>Outer item continuation.</p></li></ul>',
            html_parser,
        )

        (
            image,
            inner,
            outer_continuation,
            outer_image,
            outer,
            outer_item_continuation,
        ) = root.find("body").iter_elements()

        assert inner == ListItem("Inner item.")
        assert outer == ListItem("Outer item.")
        assert outer_continuation.metadata.parent_id is None
        assert outer_image.metadata.parent_id is None
        assert outer_item_continuation.metadata.parent_id == outer.id

    def it_examines_a_deep_and_wide_blank_subtree_once(self, monkeypatch: pytest.MonkeyPatch):
        depth, width = 30, 300
        root = etree.fromstring(
            "<ul><li>"
            + "<div>" * depth
            + "<p></p>" * width
            + "</div>" * depth
            + "<p>leading text</p></li></ul>",
            html_parser,
        )
        visits = 0

        def counting(name: str):
            iterate = getattr(etree.ElementBase, name)

            def counting_iterate(self: Flow, *args: Any, **kwargs: Any):
                nonlocal visits
                for node in iterate(self, *args, **kwargs):
                    visits += 1
                    yield node

            return counting_iterate

        for name in ("__iter__", "iter", "iterchildren", "iterdescendants", "itertext"):
            monkeypatch.setattr(Flow, name, counting(name))

        (item,) = root.find("body").iter_elements()

        assert item == ListItem("leading text")
        # -- each node is visited a small, fixed number of times, not once per enclosing wrapper --
        assert visits <= 3 * (depth + width)

    @pytest.mark.parametrize(
        ("opening", "closing"),
        [
            # -- no text at any level, each item falls back to the normal traversal --
            ("<ul><li>", "</li></ul>"),
            ("<ul><li><div>", "</div></li></ul>"),
            ("<ul><li><p> </p>", "</li></ul>"),
            ("<ul><li><figure>ignored</figure>", "</li></ul>"),
            # -- text at each level --
            ("<ul><li>text", "</li></ul>"),
            ("<ul><li><p>text</p>", "</li></ul>"),
        ],
    )
    @pytest.mark.parametrize(
        "leaf", ['<img src="https://example.com/image.png" alt="picture">', "leaf text", ""]
    )
    def it_visits_each_list_item_once_however_deeply_lists_are_nested(
        self, monkeypatch: pytest.MonkeyPatch, opening: str, closing: str, leaf: str
    ):
        # -- deep enough to expose repeated traversal, shallow enough to fail fast if it happens --
        depth = 10
        root = etree.fromstring(opening * depth + leaf + closing * depth, html_parser)
        iter_elements = ListItemBlock.iter_elements
        visits: list[ListItemBlock] = []

        def counting_iter_elements(self: ListItemBlock):
            visits.append(self)
            return iter_elements(self)

        monkeypatch.setattr(ListItemBlock, "iter_elements", counting_iter_elements)

        list(root.find("body").iter_elements())

        assert len(visits) == depth

    def it_generates_the_same_elements_on_repeated_traversal(self):
        root = etree.fromstring("<ul><li><p>lead</p>tail<p>second</p></li></ul>", html_parser)
        li = root.xpath(".//li")[0]

        first = list(li.iter_elements())
        second = list(li.iter_elements())

        assert first == second
        assert [e.text for e in second] == ["lead", "tail", "second"]
        assert all(e.metadata.parent_id == second[0].id for e in second[1:])


class DescribeFlow:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Flow`.

    The `Flow` class provides most behaviors for flow (block-level) elements.
    """

    # -- .is_phrasing -----------------------------------------------------

    def it_knows_it_is_NOT_a_phrasing_element(self):
        p = etree.fromstring("<p>Hello</p>", html_parser).xpath(".//p")[0]

        assert isinstance(p, Flow)
        assert p.is_phrasing is False

    # -- .iter_elements() -------------------------------------------------

    def it_generates_the_document_elements_from_the_Flow_element(self):
        """Phrasing siblings of child block elements are processed with text or tail.

        In the general case, a Flow element can contain text, phrasing content, and child flow
        elements.

        Each of these five lines in this example is a "paragraph" and gives rise to a distinct
        document-element.
        """
        html_text = """
          <div>
            Text of div <b>with <i>hierarchical</i>\nphrasing</b> content before first block item
            <p>Click <a href="http://blurb.io">here</a> to see the blurb for this block item. </p>
            tail of block item <b>with <i>hierarchical</i> phrasing </b> content
            <p>second block item</p>
            tail of block item <b>with <i>  hierarchical  </i></b> phrasing content
          </div>
        """
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div.iter_elements()

        e = next(elements)
        assert e == Text("Text of div with hierarchical phrasing content before first block item")
        assert e.metadata.to_dict() == {
            "emphasized_text_contents": ["with", "hierarchical", "phrasing"],
            "emphasized_text_tags": ["b", "bi", "b"],
        }
        e = next(elements)
        assert e == NarrativeText("Click here to see the blurb for this block item.")
        assert e.metadata.to_dict() == {"link_texts": ["here"], "link_urls": ["http://blurb.io"]}
        e = next(elements)
        assert e == Text("tail of block item with hierarchical phrasing content")
        assert e.metadata.to_dict() == {
            "emphasized_text_contents": ["with", "hierarchical", "phrasing"],
            "emphasized_text_tags": ["b", "bi", "b"],
        }
        e = next(elements)
        assert e == Text("second block item")
        assert e.metadata.to_dict() == {}
        e = next(elements)
        assert e == Text("tail of block item with hierarchical phrasing content")
        assert e.metadata.to_dict() == {
            "emphasized_text_contents": ["with", "hierarchical"],
            "emphasized_text_tags": ["b", "bi"],
        }
        with pytest.raises(StopIteration):
            e = next(elements)

    def it_ignores_a_processing_instruction_node(self):
        """A stray `<?xml ...?>` in the HTML must not break element iteration (issue #4358).

        `remove_pis=True` on the parser drops the processing-instruction node, so it never
        reaches the traversal as a bare `_ProcessingInstruction` (which has no `.is_phrasing`).
        """
        html_text = '<div><p>before</p><?xml version="1.0"?><p>after</p></div>'
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = list(div.iter_elements())

        assert elements == [Text("before"), Text("after")]

    # -- ._page_number ----------------------------------------------------

    def it_returns_None_when_no_data_page_number_in_tree(self):
        p = etree.fromstring("<div><p>text</p></div>", html_parser).xpath(".//p")[0]
        assert p._page_number is None

    def it_finds_page_number_from_ancestor(self):
        html = '<div data-page-number="1"><p>text</p></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        assert p._page_number == 1

    def it_prefers_the_hyphenated_page_number(self):
        """The normal attribute takes precedence when both spellings are present."""
        html = '<div data-page-number="3" data-page_number="5"><p>text</p></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        assert p._page_number == 3

    def it_finds_page_number_on_self(self):
        html = '<div data-page-number="3"><span>text</span></div>'
        div = etree.fromstring(html, html_parser).xpath(".//div")[0]
        assert div._page_number == 3

    def it_returns_nearest_ancestors_page_number(self):
        html = '<div data-page-number="1"><div data-page-number="2"><p>text</p></div></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        assert p._page_number == 2

    def it_returns_None_for_non_numeric_data_page_number(self):
        html = '<div data-page-number="abc"><p>text</p></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        assert p._page_number is None

    def it_falls_back_to_outer_page_number_when_inner_is_non_numeric(self):
        html = '<div data-page-number="1"><div data-page-number="abc"><p>text</p></div></div>'
        p = etree.fromstring(html, html_parser).xpath(".//p")[0]
        assert p._page_number == 1

    def it_finds_page_number_of_a_block_nested_in_hundreds_of_unrecognized_elements(self):
        """Unrecognized elements are Flow, so each one is an ancestor searched for a page number.

        That search happens while phrasing traversal is already one or more stack frames deep for
        each of those elements, so it must not add a stack frame per ancestor.
        """
        html = f'<div data-page-number="7">{"<foobar>" * 250}<p>text</p></div>'
        div = etree.fromstring(html, html_parser).xpath(".//div")[0]

        (element,) = div.iter_elements()

        assert element == Text("text")
        assert element.metadata.page_number == 7

    # -- ._element_from_text_or_tail() ------------------------------------

    def it_assembles_text_and_tail_document_elements_to_help(self):
        """Text and tails and their phrasing content are both processed the same way."""
        html_text = "<div>The \n Roman <b>poet <i>   Virgil</i> gave</b> his <q>pet</q> fly</div>"
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div._element_from_text_or_tail(div.text, deque(div), Text)

        e = next(elements)
        # -- element text is normalized --
        assert e == Text("The Roman poet Virgil gave his pet fly")
        # -- individual annotations are consolidated --
        assert e.metadata.to_dict() == {
            "emphasized_text_contents": ["poet", "Virgil", "gave"],
            "emphasized_text_tags": ["b", "bi", "b"],
        }

    def but_it_does_not_generate_a_document_element_when_only_whitespace_is_contained(self):
        html_text = "<div>   <b> \n <i>  \n </i>  </b>   <q> \n </q> \n  </div>"
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div._element_from_text_or_tail(div.text, deque(div), Text)

        with pytest.raises(StopIteration):
            next(elements)

    def it_uses_the_specified_element_class_to_form_the_document_element(self):
        html_text = "<div>\n  The line-storm clouds fly tattered and swift\n</div>"
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div._element_from_text_or_tail(div.text, deque(div), Address)

        e = next(elements)
        assert e == Address("The line-storm clouds fly tattered and swift")
        assert e.metadata.to_dict() == {}
        with pytest.raises(StopIteration):
            next(elements)

    def and_it_selects_the_document_element_class_by_analyzing_the_text_when_not_specified(self):
        html_text = "<div>\n  The line-storm clouds fly tattered and swift,\n</div>"
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div._element_from_text_or_tail(div.text, deque(div))

        assert next(elements) == NarrativeText("The line-storm clouds fly tattered and swift,")

    def but_it_does_not_generate_a_document_element_when_only_a_bullet_character_is_contained(self):
        html_text = "<div> * </div>"
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        elements = div._element_from_text_or_tail(div.text, deque(div))

        with pytest.raises(StopIteration):
            next(elements)

    # -- ._iter_text_segments() -------------------------------------------

    @pytest.mark.parametrize(
        ("html_text", "expected_value"),
        [
            (  # -- text with no phrasing --
                "<p>Ford... you're turning into a penguin.<p>",
                [("Ford... you're turning into a penguin.", {})],
            ),
            (  # -- text with phrasing --
                "<p>Ford... <b>you're turning</b> into\na <i>penguin</i>.<p>",
                [
                    ("Ford... ", {}),
                    (
                        "you're turning",
                        {"emphasized_text_contents": "you're turning", "emphasized_text_tags": "b"},
                    ),
                    (" into\na ", {}),
                    (
                        "penguin",
                        {"emphasized_text_contents": "penguin", "emphasized_text_tags": "i"},
                    ),
                    (".", {}),
                ],
            ),
            (  # -- text with nested phrasing --
                "<p>Ford... <b>you're <i>turning</i></b> into a penguin.<p>",
                [
                    ("Ford... ", {}),
                    (
                        "you're ",
                        {"emphasized_text_contents": "you're", "emphasized_text_tags": "b"},
                    ),
                    (
                        "turning",
                        {"emphasized_text_contents": "turning", "emphasized_text_tags": "bi"},
                    ),
                    (" into a penguin.", {}),
                ],
            ),
        ],
    )
    def it_recursively_generates_text_segments_from_text_and_phrasing_to_help(
        self, html_text: str, expected_value: list[Annotation]
    ):
        p = etree.fromstring(html_text, html_parser).xpath(".//p")[0]
        text_segments = list(p._iter_text_segments(p.text, deque(p)))

        assert text_segments == expected_value


class DescribeHeading:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Heading`."""

    @pytest.fixture(
        params=[
            (
                '<h2><div></div>Set up<img src="/b.svg" alt="badge">New</h2>',
                [Title("Set up"), Image("badge"), Text("New")],
            ),
            (
                '<h2><img src="/i.svg" alt="Icon">Set up<img src="/b.svg" alt="badge">New</h2>',
                [Image("Icon"), Title("Set up"), Image("badge"), Text("New")],
            ),
        ],
        ids=["empty-block-first", "image-first"],
    )
    def heading_and_elements(self, request: pytest.FixtureRequest) -> tuple[Flow, list[Element]]:
        html_text, expected_elements = request.param
        return etree.fromstring(html_text, html_parser).xpath(".//h2")[0], expected_elements

    def it_generates_the_same_elements_on_repeated_traversal(
        self, heading_and_elements: tuple[Flow, list[Element]]
    ):
        h2, expected_elements = heading_and_elements

        assert list(h2.iter_elements()) == expected_elements
        assert list(h2.iter_elements()) == expected_elements

    def and_it_does_so_while_another_traversal_is_abandoned_or_paused(
        self, heading_and_elements: tuple[Flow, list[Element]]
    ):
        h2, expected_elements = heading_and_elements

        for n in range(1, len(expected_elements) + 1):
            other_traversal = h2.iter_elements()
            assert [next(other_traversal) for _ in range(n)] == expected_elements[:n]

            assert list(h2.iter_elements()) == expected_elements
            assert list(other_traversal) == expected_elements[n:]


class DescribePre:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Pre`.

    The `Pre` class specializes behaviors for the `<pre>` (pre-formatted text) element.
    """

    def it_preserves_the_whitespace_of_its_phrasing_only_contents(self):
        """A `<pre>` element can contain only phrasing content."""
        html_text = (
            "<pre>\n"
            "  The Answer to the Great Question...   Of Life, the Universe and Everything...\n"
            "  Is... Forty-two, said Deep Thought, with infinite majesty and calm.\n"
            "</pre>\n"
        )
        pre = etree.fromstring(html_text, html_parser).xpath(".//pre")[0]

        elements = pre.iter_elements()

        e = next(elements)
        assert e == CodeSnippet(
            "  The Answer to the Great Question...   Of Life, the Universe and Everything...\n"
            "  Is... Forty-two, said Deep Thought, with infinite majesty and calm."
        )
        with pytest.raises(StopIteration):
            next(elements)

    @pytest.mark.parametrize(
        ("html_text", "expected_value"),
        [
            # -- a newline in the 0th position of pre.text is dropped --
            ("<pre>\n  foo  </pre>", "  foo  "),
            # -- but not when preceded by any other whitespace --
            ("<pre> \n  foo  </pre>", " \n  foo  "),
            # -- and only one is dropped --
            ("<pre>\n\n  foo  </pre>", "\n  foo  "),
            # -- a newline in the -1th position is dropped --
            ("<pre>  foo  \n</pre>", "  foo  "),
            # -- but not when followed by any other whitespace --
            ("<pre>  foo  \n </pre>", "  foo  \n "),
            # -- and only one is dropped --
            ("<pre>  foo  \n\n</pre>", "  foo  \n"),
            # -- a newline in both positions are both dropped --
            ("<pre>\n  foo  \n</pre>", "  foo  "),
            # -- or not when not at the absolute edge --
            ("<pre> \n  foo  \n </pre>", " \n  foo  \n "),
        ],
    )
    def but_it_strips_a_single_leading_or_trailing_newline(
        self, html_text: str, expected_value: str
    ):
        """Content starts on next line when opening `<pre>` tag is immediately followed by `\n`"""
        pre = etree.fromstring(html_text, html_parser).xpath(".//pre")[0]
        e = next(pre.iter_elements())

        assert e.text == expected_value

    def it_assigns_emphasis_and_link_metadata_when_contents_have_those_phrasing_elements(self):
        html_text = '<pre>You\'re <b>turning</b> into a <a href="http://eie.io">penguin</a>.</pre>'
        pre = etree.fromstring(html_text, html_parser).xpath(".//pre")[0]

        e = next(pre.iter_elements())

        assert e.text == "You're turning into a penguin."
        assert e.metadata.emphasized_text_contents == ["turning"]
        assert e.metadata.emphasized_text_tags == ["b"]
        assert e.metadata.link_texts == ["penguin"]
        assert e.metadata.link_urls == ["http://eie.io"]

    def it_generates_CodeSnippet_elements_to_preserve_code_formatting(self):
        """Pre elements should generate CodeSnippet elements, not generic Text elements.

        This ensures code formatting (whitespace, line breaks) is preserved during chunking.
        """
        html_text = "<pre>def hello():\n    print('Hello')\n    return True</pre>"
        pre = etree.fromstring(html_text, html_parser).xpath(".//pre")[0]

        e = next(pre.iter_elements())

        assert isinstance(e, CodeSnippet)
        assert e.text == "def hello():\n    print('Hello')\n    return True"


class DescribeRemovedBlock:
    """Isolated unit-test suite for `unstructured.partition.html.parser.RemovedBlock`.

    This class is used for block level items we want to skip like `<hr/>` and `<figure>`.
    """

    def it_is_skipped_during_parsing(self):
        html_text = """
          <div>
            <hr/>
            <figure>
              <img src="/media/cc0-images/elephant-660-480.jpg" alt="Elephant at sunset" />
              <figcaption>An elephant at sunset</figcaption>
            </figure>
            <p>Content we want.</p>
          </div>
          """
        div = etree.fromstring(html_text, html_parser).xpath(".//div")[0]

        assert list(div.iter_elements()) == [NarrativeText("Content we want.")]


# -- TABLE ---------------------------------------------------------------------------------------


class DescribeTableBlock:
    """Isolated unit-test suite for `unstructured.partition.html.parser.TableBlock`."""

    @pytest.mark.parametrize(
        ("cell", "expected_text"),
        [
            ("$<b>1,200</b>.50", "$1,200.50"),
            ("H<sub>2</sub>O", "H2O"),
            ('<a href="u">Berlin</a>, Germany', "Berlin, Germany"),
            ('(<a href="u"><u>Someone</u></a> said)', "(Someone said)"),
            ("e<i>mph</i>asis", "emphasis"),
            ("<span>-</span>5<span>%</span>", "-5%"),
            ("<font>1,</font><ix:nonFraction>200</ix:nonFraction>", "1,200"),
            ("AT<b>&amp;</b>T", "AT&T"),
        ],
    )
    def it_keeps_a_word_or_number_whole_across_inline_markup(self, cell: str, expected_text: str):
        assert self._table(cell).text == expected_text

    @pytest.mark.parametrize(
        "cell",
        [
            "<b>net</b> <i>price</i>",
            "<b>net </b>price",
            "net<b> price</b>",
            "net<b> </b>price",
            "\n    <span>\n      net\n    </span>\n    <span>price</span>\n  ",
            "net<b>&nbsp;</b>price",
        ],
    )
    def it_reduces_whitespace_at_the_edge_of_inline_markup_to_one_space(self, cell: str):
        assert self._table(cell).text == "net price"

    @pytest.mark.parametrize(
        ("cell", "expected_text"),
        [
            ("<p>one</p><p>two</p>", "one two"),
            ("one<div>two</div>three", "one two three"),
            ("<span><p>one</p></span>two", "one two"),
            ("one<br>two", "one two"),
            ("<ul><li>one</li><li>two</li></ul>", "one two"),
            ("<table><tr><th>one</th><td>two</td></tr><tr><td>three</td></tr></table>",
             "one two three"),
            ('one<img src="x.png" alt="two">three', "one two three"),
            ("<select><option selected>one</option><option selected>two</option></select>",
             "one two"),
            ("<select><option>one</option><option>two</option></select>", "one two"),
            ("one<button>two</button>three", "one two three"),
            ("<label>one</label><textarea>two</textarea>", "one two"),
            ("<legend>one</legend>two", "one two"),
            ("<fieldset>one</fieldset>two", "one two"),
            ("<figcaption>one</figcaption><figcaption>two</figcaption>", "one two"),
            ("10<sup>6</sup>Pa", "10 6 Pa"),
            ("<math><msup><mn>10</mn><mn>6</mn></msup></math>", "10 6"),
            (
                '<span class="katex"><span class="katex-mathml"><math><semantics>'
                "<msup><mi>x</mi><mn>2</mn></msup>"
                '<annotation encoding="application/x-tex">x^2</annotation>'
                "</semantics></math></span>"
                '<span class="katex-html"><span>x</span><span>2</span></span></span>',
                "x 2 x^2 x 2",
            ),
        ],
    )  # fmt: skip
    def it_keeps_separate_content_separate(self, cell: str, expected_text: str):
        assert self._table(cell).text == expected_text

    @pytest.mark.parametrize(
        ("cell", "expected_text"),
        [
            ('1,234<span style="vertical-align:super">1</span>', "1,234 1"),
            ('1,234<a href="#fn1">1</a>', "1,234 1"),
            ("5<small>1/2</small>", "5 1/2"),
            ("<s>100</s><b>80</b>", "100 80"),
            ("<span>2024</span><i></i><span>2025</span>", "2024 2025"),
            ("\u0967<b>\u0968</b>", "\u0967 \u0968"),
            ("26.1%<span>1</span>", "26.1% 1"),
            ("(64,879)<span>1</span>", "(64,879) 1"),
            ("<span>$100</span><span>$200</span>", "$100 $200"),
            ("<span>\u20ac100</span><span>\u20ac200</span>", "\u20ac100 \u20ac200"),
            ("<span>12%</span><span>$200</span>", "12% $200"),
            ("<span>(100)</span><span>$200</span>", "(100) $200"),
        ],
    )
    def it_does_not_merge_two_numbers_split_by_inline_markup(self, cell: str, expected_text: str):
        assert self._table(cell).text == expected_text

    @pytest.mark.parametrize(
        ("cell", "expected_text"),
        [
            ('26.1%<span style="vertical-align:super">1</span>', "26.1% 1"),
            ('(64,879)<span style="vertical-align:super">1</span>', "(64,879) 1"),
            ('1,234.<span style="vertical-align:super">2</span>', "1,234. 2"),
            ('Total<span style="font-size:7pt; Vertical-Align : TOP">a</span>', "Total a"),
            (
                '<span style="display:block">Total</span><span style="display:block">assets</span>',
                "Total assets",
            ),
            ('Total<b style="color:red;display: table-cell">assets</b>', "Total assets"),
            ('1,234.<span style="position:relative;top:-3.5pt">2</span>', "1,234. 2"),
            ('1,234.<span style="position: relative; bottom: .5em">2</span>', "1,234. 2"),
            ('1,234.<span style="vertical-align:4pt">2</span>', "1,234. 2"),
            ('1,234.<span style="vertical-align: 0.5em">2</span>', "1,234. 2"),
            (
                '<span style="float:left">Total</span><span style="float:right">assets</span>',
                "Total assets",
            ),
            (
                '<span style="display:none">Smith, John</span><a href="u">John Smith</a>',
                "Smith, John John Smith",
            ),
            (
                '<span style="visibility: hidden">Smith, John</span><a href="u">John Smith</a>',
                "Smith, John John Smith",
            ),
            ('<span hidden>Smith, John</span><a href="u">John Smith</a>', "Smith, John John Smith"),
            ('<span style="padding-right:1em">Total</span><span>assets</span>', "Total assets"),
            ('Total<span style="color:red; Padding-Left: .5em">assets</span>', "Total assets"),
            ('<span style="margin-right:0.05in">Total</span><span>assets</span>', "Total assets"),
            ('Total<span style="margin-left:4px">assets</span>', "Total assets"),
            ('Total<span style="padding:0 4px">assets</span>', "Total assets"),
            ('Total<span style="margin:2px">assets</span>', "Total assets"),
            ('Total<span style="margin:0 0 0 4px">assets</span>', "Total assets"),
        ],
    )
    def it_keeps_content_separate_that_only_its_style_sets_apart(
        self, cell: str, expected_text: str
    ):
        table = self._table(cell)

        assert table.text == expected_text
        assert table.metadata.text_as_html == (f"<table><tr><td>{expected_text}</td></tr></table>")

    @pytest.mark.parametrize(
        ("cell", "expected_text"),
        [
            ('$<b style="vertical-align:baseline">1,200</b>.50', "$1,200.50"),
            ('H<span style="vertical-align:sub">2</span>O', "H2O"),
            ('e<span style="display:inline-block">mph</span>asis', "emphasis"),
            ('H<span style="vertical-align:-2pt">2</span>O', "H2O"),
            ('H<span style="position:relative;top:2pt">2</span>O', "H2O"),
            ('e<span style="vertical-align:0">mph</span>asis', "emphasis"),
            ('e<span style="position:relative;top:0;bottom:0pt">mph</span>asis', "emphasis"),
            ('e<span style="x-display:block">mph</span>asis', "emphasis"),
            ('e<span style="visibility:visible">mph</span>asis', "emphasis"),
            ('e<span style="margin-left:0;padding-right:0.0em">mph</span>asis', "emphasis"),
            ('e<span style="margin:0;padding:0px 0px">mph</span>asis', "emphasis"),
            ('e<span style="padding-top:2px;margin-bottom:1em">mph</span>asis', "emphasis"),
            ('e<span style="padding:2px 0">mph</span>asis', "emphasis"),
            ('e<span style="margin:0 0 4px">mph</span>asis', "emphasis"),
        ],
    )
    def it_keeps_a_word_whole_when_its_style_does_not_set_a_part_apart(
        self, cell: str, expected_text: str
    ):
        assert self._table(cell).text == expected_text

    def it_separates_the_symbols_of_nested_math(self):
        cell = '<span class="katex">x' * 100 + "</span>y" * 100

        assert self._table(cell).text == " ".join("x" * 100 + "y" * 100)

    def it_separates_the_symbols_of_math_in_a_selected_option(self):
        cell = "<math><select><option selected>x<b>y</b></option></select></math>"

        assert self._table(cell).text == "x y"

    def it_reads_a_style_with_a_very_long_number(self):
        """This takes many minutes when the pattern backtracks over the digits."""
        cell = f'e<span style="margin:{"1" * 200_000}_">mph</span>asis'

        assert self._table(cell).text == "emphasis"

    def it_preserves_a_line_break_inside_math(self):
        table = self._table("<math><annotation>x\ny</annotation></math>")

        assert table.text == "x\ny"

    def it_escapes_the_joined_text_in_text_as_html(self):
        table = self._table("<b>&lt;i</b>&gt; &amp; <span>&quot;x&quot;</span>")

        assert table.text == '<i> & "x"'
        assert table.metadata.text_as_html == (
            "<table><tr><td>&lt;i&gt; &amp; &quot;x&quot;</td></tr></table>"
        )

    def it_preserves_a_line_break_inside_a_text_node(self):
        table = self._table("one\ntwo <b>three</b>")

        assert table.text == "one\ntwo three"
        assert table.metadata.text_as_html == "<table><tr><td>one<br/>two three</td></tr></table>"

    def it_keeps_a_word_whole_in_a_caption(self):
        table_element = self._parse(
            "<table><caption>CO<sub>2</sub> levels</caption><tr><td>low</td></tr></table>"
        )

        assert table_element.text == "CO2 levels low"
        assert table_element.metadata.text_as_html == (
            "<table><caption>CO2 levels</caption><tr><td>low</td></tr></table>"
        )

    # -- fixtures --------------------------------------------------------------------------------

    def _table(self, cell: str) -> Element:
        """The `Table` element of a one-cell table holding the HTML `cell`."""
        return self._parse(f"<table><tr><td>{cell}</td></tr></table>")

    def _parse(self, html_text: str) -> Element:
        table = etree.fromstring(html_text, html_parser).xpath(".//table")[0]
        (element,) = table.iter_elements()
        return element


# -- PHRASING (INLINE) ELEMENTS ------------------------------------------------------------------


class DescribePhrasing:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Phrasing`.

    The `Phrasing` class provides most behaviors for phrasing (inline) elements.
    """

    # -- .is_phrasing -----------------------------------------------------

    def it_knows_it_is_a_phrasing_element(self):
        b = etree.fromstring("<b>Hello</b>", html_parser).xpath(".//b")[0]

        assert isinstance(b, Phrasing)
        assert b.is_phrasing is True

    # -- .iter_text_segments() --------------------------------------------

    @pytest.mark.parametrize(
        ("html_text", "expected_value"),
        [
            # -- an empty element produces no text segments --
            ("<code></code>", []),
            # -- element text produces one segment --
            ("<data> foo </data>", [(" foo ", {})]),
            # -- element tail produces one segment --
            ("<dfn/> bar ", [(" bar ", {})]),
            # -- element descendants each produce one segment --
            ("<kbd><mark>foo <meter>bar</meter></mark></kbd>", [("foo ", {}), ("bar", {})]),
            # -- and any combination produces a segment for each text, child, and tail --
            (
                "<kbd> <mark>foo <meter>bar</meter> baz</mark> </kbd>",
                [
                    (" ", {}),
                    ("foo ", {}),
                    ("bar", {}),
                    (" baz", {}),
                    (" ", {}),
                ],
            ),
        ],
    )
    def it_generates_text_segments_for_its_text_and_children_and_tail(
        self, html_text: str, expected_value: list[TextSegment]
    ):
        e = etree.fromstring(html_text, html_parser).xpath(".//body")[0][0]
        assert list(e.iter_text_segments()) == expected_value

    @pytest.mark.parametrize(
        ("html_text", "expected_value"),
        [
            # -- Phrasing with nested block but no text or tail produces only element for block --
            ("<strong><p>aaa</p></strong>", [Text("aaa")]),
            # -- Phrasing with text produces annotated text-segment for the text --
            (
                "<strong>aaa<p>bbb</p></strong>",
                [
                    TextSegment(
                        "aaa", {"emphasized_text_contents": "aaa", "emphasized_text_tags": "b"}
                    ),
                    Text("bbb"),
                ],
            ),
            # -- Phrasing with tail produces annotated text-segment for the tail --
            (
                "<strong><p>aaa</p>bbb</strong>",
                [
                    Text("aaa"),
                    TextSegment(
                        "bbb", {"emphasized_text_contents": "bbb", "emphasized_text_tags": "b"}
                    ),
                ],
            ),
            # -- Phrasing with text, nested block, and tail produces all three --
            (
                "<strong>aaa<p>bbb</p>ccc</strong>",
                [
                    TextSegment(
                        "aaa", {"emphasized_text_contents": "aaa", "emphasized_text_tags": "b"}
                    ),
                    Text("bbb"),
                    TextSegment(
                        "ccc", {"emphasized_text_contents": "ccc", "emphasized_text_tags": "b"}
                    ),
                ],
            ),
        ],
    )
    def but_it_can_also_generate_an_element_when_it_has_a_nested_block_element(
        self, html_text: str, expected_value: list[TextSegment | Element]
    ):
        e = etree.fromstring(html_text, html_parser).xpath(".//body")[0][0]
        assert list(e.iter_text_segments()) == expected_value

    # -- ._annotation() ---------------------------------------------------

    def it_forms_its_annotations_from_emphasis(self):
        cite = etree.fromstring("<cite/>", html_parser).xpath(".//cite")[0]
        assert cite._annotation("\n  foobar\n  ", "bi") == {
            "emphasized_text_contents": "foobar",
            "emphasized_text_tags": "bi",
        }

    @pytest.mark.parametrize("text", ["", "\n  \t  "])
    def but_not_when_text_is_empty_or_whitespace(self, text: str):
        cite = etree.fromstring("<cite/>", html_parser).xpath(".//cite")[0]
        assert cite._annotation(text, "bi") == {}

    def and_not_when_there_is_no_emphasis(self):
        cite = etree.fromstring("<cite/>", html_parser).xpath(".//cite")[0]
        assert cite._annotation("foobar", "") == {}

    # -- ._inside_emphasis() ----------------------------------------------

    @pytest.mark.parametrize("enclosing_emphasis", ["", "b", "bi"])
    def it_uses_the_enclosing_emphasis_as_the_default_inside_emphasis(
        self, enclosing_emphasis: str
    ):
        """Inside emphasis is applied to text inside the phrasing element (but not its tail).

        The `._inside_emphasis()` method is overridden by Bold and Italic classes which add their
        specific emphasis characters.
        """
        abbr = etree.fromstring("<abbr/>", html_parser).xpath(".//abbr")[0]
        assert abbr._inside_emphasis(enclosing_emphasis) == enclosing_emphasis

    # -- ._iter_child_text_segments() -------------------------------------

    @pytest.mark.parametrize(
        ("html_text", "expected_value"),
        [
            # -- a phrasing element with no children produces no text segments
            # -- (element text is handled elsewhere)
            ("<abbr>aaa</abbr>", []),
            # -- child phrasing element produces text-segment for its text --
            ("<bdi>x<bdo>bbb</bdo></bdi>", [TextSegment("bbb", {})]),
            # -- and also for its tail when it has one --
            ("<bdi>x<bdo>bbb</bdo>ccc</bdi>", [TextSegment("bbb", {}), TextSegment("ccc", {})]),
            # -- nested phrasing recursively each produce a segment for text and tail, in order --
            (
                "<big>xxx<cite>aaa<code>bbb<data>ccc</data>ddd</code>eee</cite>fff</big>",
                [
                    TextSegment("aaa", {}),
                    TextSegment("bbb", {}),
                    TextSegment("ccc", {}),
                    TextSegment("ddd", {}),
                    TextSegment("eee", {}),
                    TextSegment("fff", {}),
                ],
            ),
        ],
    )
    def it_generates_text_segments_for_its_children_and_their_tails(
        self, html_text: str, expected_value: list[TextSegment]
    ):
        e = etree.fromstring(html_text, html_parser).xpath(".//body")[0][0]
        assert list(e._iter_child_text_segments("")) == expected_value

    @pytest.mark.parametrize(
        ("html_text", "inside_emphasis", "expected_value"),
        [
            # -- a phrasing element with no block children produces no elements --
            ("<dfn></dfn>", "", []),
            # -- a child block element produces an element --
            ("<kbd><p>aaa</p></kbd>", "", [Text("aaa")]),
            # -- a child block element with a tail also produces a text-segment for the tail --
            ("<kbd><p>aaa</p>bbb</kbd>", "", [Text("aaa"), TextSegment("bbb", {})]),
            # -- and also text-segments for phrasing following the tail --
            (
                "<kbd><p>aaa</p>bbb<mark>ccc</mark>ddd</kbd>",
                "",
                [
                    Text("aaa"),
                    TextSegment("bbb", {}),
                    TextSegment("ccc", {}),
                    TextSegment("ddd", {}),
                ],
            ),
            # -- and emphasis is applied before and after block-item --
            (
                "<strong><q>aaa</q><p>bbb</p>ccc<s>ddd</s>eee</strong>",
                "b",
                [
                    TextSegment(
                        "aaa", {"emphasized_text_contents": "aaa", "emphasized_text_tags": "b"}
                    ),
                    Text("bbb"),
                    TextSegment(
                        "ccc", {"emphasized_text_contents": "ccc", "emphasized_text_tags": "b"}
                    ),
                    TextSegment(
                        "ddd", {"emphasized_text_contents": "ddd", "emphasized_text_tags": "b"}
                    ),
                    TextSegment(
                        "eee", {"emphasized_text_contents": "eee", "emphasized_text_tags": "b"}
                    ),
                ],
            ),
        ],
    )
    def and_it_generates_elements_for_its_block_children(
        self, html_text: str, inside_emphasis: str, expected_value: list[TextSegment | Element]
    ):
        e = etree.fromstring(html_text, html_parser).xpath(".//body")[0][0]
        assert list(e._iter_child_text_segments(inside_emphasis)) == expected_value

    # -- ._iter_text_segments_from_block_tail_and_phrasing() --------------

    @pytest.mark.parametrize(
        ("html_text", "emphasis", "expected_value"),
        [
            # -- no tail and no contiguous phrasing produces no text-segments --
            ("<cite><p/></cite>", "", []),
            # -- tail produces a text-segment --
            ("<cite><p/>aaa</cite>", "", [TextSegment("aaa", {})]),
            # -- contiguous phrasing produces a text-segment --
            ("<cite><p/><s>aaa</s></cite>", "", [TextSegment("aaa", {})]),
            # -- tail of contiguous phrasing also produces a text-segment --
            ("<bdi><p/><s>aaa</s>bbb</bdi>", "", [TextSegment("aaa", {}), TextSegment("bbb", {})]),
            # -- nested phrasing produces a text-segment --
            (
                "<sub><p/>aaa<s>bbb<q>ccc</q>ddd</s>eee</sub>",
                "",
                [
                    TextSegment("aaa", {}),
                    TextSegment("bbb", {}),
                    TextSegment("ccc", {}),
                    TextSegment("ddd", {}),
                    TextSegment("eee", {}),
                ],
            ),
            # -- and emphasis is added to each text-segment when specified --
            (
                "<strong><p/>aaa<s>bbb<i>ccc</i>ddd</s>eee</strong>",
                "b",
                [
                    TextSegment(
                        "aaa", {"emphasized_text_contents": "aaa", "emphasized_text_tags": "b"}
                    ),
                    TextSegment(
                        "bbb", {"emphasized_text_contents": "bbb", "emphasized_text_tags": "b"}
                    ),
                    TextSegment(
                        "ccc", {"emphasized_text_contents": "ccc", "emphasized_text_tags": "bi"}
                    ),
                    TextSegment(
                        "ddd", {"emphasized_text_contents": "ddd", "emphasized_text_tags": "b"}
                    ),
                    TextSegment(
                        "eee", {"emphasized_text_contents": "eee", "emphasized_text_tags": "b"}
                    ),
                ],
            ),
            # -- a block item nested in contiguous phrasing produces an Element --
            (
                "<cite><p/>aaa<abbr>bbb<p>ccc</p>ddd</abbr>eee</cite>",
                "",
                [
                    TextSegment("aaa", {}),
                    TextSegment("bbb", {}),
                    Text("ccc"),
                    TextSegment("ddd", {}),
                    TextSegment("eee", {}),
                ],
            ),
        ],
    )
    def it_generates_text_segments_from_the_tail_and_contiguous_phrasing(
        self, html_text: str, emphasis: str, expected_value: list[TextSegment | Element]
    ):
        e = etree.fromstring(html_text, html_parser).xpath(".//body")[0][0]
        p = e.xpath("./p")[0]
        tail = p.tail or ""
        q = deque(e[1:])

        assert (
            list(e._iter_text_segments_from_block_tail_and_phrasing(tail, q, emphasis))
            == expected_value
        )


class DescribeAnchor:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Anchor`.

    The `Anchor` class is used for `<a>` tags and provides link metadata.
    """

    # -- .iter_text_segments() --------------------------------------------

    @pytest.mark.parametrize(
        ("html_text", "emphasis", "expected_value"),
        [
            # -- produces no text-segment or annotation for anchor.text when there is none --
            ('<a href="http://abc.com"></a>', "", []),
            # -- but it produces a text-segment for the tail if there is one --
            ('<a href="http://abc.com"></a> long tail ', "", [TextSegment(" long tail ", {})]),
            # -- produces text-segment but no annotation for anchor.text when it is whitespace --
            ('<a href="http://abc.com">  </a>', "", [TextSegment("  ", {})]),
            # -- produces text-segment and annotation for anchor text. Note `link_texts:`
            # -- annotation value is whitespace-normalized but text-segment text is not.
            (
                '<a href="http://abc.com"> click here </a>',
                "",
                [
                    TextSegment(
                        " click here ",
                        {"link_texts": ["click here"], "link_urls": ["http://abc.com"]},
                    )
                ],
            ),
            # -- produces text-segment for both text and tail when present --
            (
                '<a href="http://abc.com"> click here </a> long tail',
                "",
                [
                    TextSegment(
                        " click here ",
                        {"link_texts": ["click here"], "link_urls": ["http://abc.com"]},
                    ),
                    TextSegment(" long tail", {}),
                ],
            ),
            # -- nested phrasing inside <a> element is handled as expected --
            (
                '<p>I am <a href="http://eie.io">one <u>with<i> the</i></u> Force</a>.</p>',
                "",
                [
                    TextSegment(
                        "one with the Force",
                        {
                            "emphasized_text_contents": ["the"],
                            "emphasized_text_tags": ["i"],
                            "link_texts": ["one with the Force"],
                            "link_urls": ["http://eie.io"],
                        },
                    ),
                    TextSegment(".", {}),
                ],
            ),
            # -- enclosing_emphasis is applied to all segments --
            (
                '<p>I am <strong><a href="http://eie.io">one with</a> the Force.</strong></p>',
                "b",
                [
                    TextSegment(
                        "one with",
                        {
                            "emphasized_text_contents": ["one with"],
                            "emphasized_text_tags": ["b"],
                            "link_texts": ["one with"],
                            "link_urls": ["http://eie.io"],
                        },
                    ),
                    TextSegment(
                        " the Force.",
                        {
                            "emphasized_text_contents": "the Force.",
                            "emphasized_text_tags": "b",
                        },
                    ),
                ],
            ),
        ],
    )
    def it_generates_link_annotated_text_segments_for_its_text_and_a_tail_text_segment(
        self, html_text: str, emphasis: str, expected_value: list[TextSegment]
    ):
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        assert list(a.iter_text_segments(emphasis)) == expected_value

    def it_generates_enclosed_block_items_as_separate_elements(self):
        html_text = """<a href="http://eie.io">I am <p>one with</p> the Force.</a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a.iter_text_segments("b")) == [
            TextSegment(
                "I am ",
                {
                    "emphasized_text_contents": ["I am"],
                    "emphasized_text_tags": ["b"],
                    "link_texts": ["I am"],
                    "link_urls": ["http://eie.io"],
                },
            ),
            Text("one with"),
            TextSegment(
                " the Force.",
                {
                    "emphasized_text_contents": "the Force.",
                    "emphasized_text_tags": "b",
                },
            ),
        ]

    def and_it_annotates_first_enclosed_block_Element_when_no_non_whitespace_phrase_appears_first(
        self,
    ):
        html_text = """<a href="http://eie.io"> \n <p>I am one with</p> the Force.</a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        actual = list(a.iter_text_segments("i"))

        assert actual == [
            TextSegment(" \n ", {}),
            NarrativeText("I am one with"),
            TextSegment(
                " the Force.",
                {
                    "emphasized_text_contents": "the Force.",
                    "emphasized_text_tags": "i",
                },
            ),
        ]
        element = actual[1]
        assert element.metadata.link_texts == ["I am one with"]
        assert element.metadata.link_urls == ["http://eie.io"]

    # -- ._iter_phrases_and_elements() ------------------------------------

    def it_divides_the_anchor_contents_but_not_tail_into_phrases_and_elements(self):
        html_text = """
          <a href="http://eie.io">But always <p>see first.</p> Otherwise you </a> will only see
        """
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrases_and_elements(emphasis="")) == [
            (TextSegment("But always ", {}),),
            NarrativeText("see first."),
            (TextSegment(" Otherwise you ", {}),),
        ]

    # -- ._iter_phrasing() ------------------------------------------------

    def it_generates_zero_items_when_both_text_and_q_are_empty(self):
        html_text = """<a href="http://eie.io"></a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        with pytest.raises(StopIteration):
            next(a._iter_phrasing(text="", q=deque([]), emphasis=""))

    def it_generates_a_phrase_when_only_text_is_present(self):
        html_text = """<a href="http://eie.io">\n  But always see first.\n</a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrasing(text=a.text, q=deque(a), emphasis="")) == [
            (TextSegment("\n  But always see first.\n", {}),)
        ]

    def and_it_generates_a_phrase_when_that_text_is_followed_by_a_phrasing_element(self):
        html_text = """<a href="http://eie.io">But always <b>see <i>first</i></b>. Otherwise</a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrasing(text=a.text, q=deque(a), emphasis="")) == [
            (
                TextSegment("But always ", {}),
                TextSegment(
                    "see ",
                    {
                        "emphasized_text_contents": "see",
                        "emphasized_text_tags": "b",
                    },
                ),
                TextSegment(
                    "first",
                    {
                        "emphasized_text_contents": "first",
                        "emphasized_text_tags": "bi",
                    },
                ),
                TextSegment(". Otherwise", {}),
            )
        ]

    def it_ends_the_phrase_at_the_end_of_the_element(self):
        html_text = """<a href="http://eie.io">But always see first.</a> Otherwise you will """
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrasing(text=a.text, q=deque(a), emphasis="")) == [
            (TextSegment("But always see first.", {}),)
        ]

    def but_it_ends_at_a_block_element_if_one_occurs_first(self):
        html_text = """<a href="http://eie.io">But always see first. <p>Otherwise you </p> </a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrasing(text=a.text, q=deque(a), emphasis="")) == [
            (TextSegment("But always see first. ", {}),)
        ]

    def it_generates_an_element_for_a_block_item_nested_inside_phrasing(self):
        html_text = """
          <a href="http://eie.io">But <strong>always <p>see first.</p>Otherwise</strong> you </a>
        """
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]

        assert list(a._iter_phrasing(text=a.text, q=deque(a), emphasis="")) == [
            (
                TextSegment("But ", {}),
                TextSegment(
                    "always ",
                    {
                        "emphasized_text_contents": "always",
                        "emphasized_text_tags": "b",
                    },
                ),
            ),
            NarrativeText("see first."),
            (
                TextSegment(
                    "Otherwise",
                    {
                        "emphasized_text_contents": "Otherwise",
                        "emphasized_text_tags": "b",
                    },
                ),
                TextSegment(" you ", {}),
            ),
        ]

    # -- ._link_annotate_element() ----------------------------------------

    def it_adds_link_metadata_to_an_element_to_help(self):
        html_text = """<a href="http://eie.io"></a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        element = Text("aaa")

        e = a._link_annotate_element(element)

        assert e is element
        assert e.metadata.link_texts == ["aaa"]
        assert e.metadata.link_urls == ["http://eie.io"]

    def and_it_preserves_any_existing_link_metadata_on_the_element(self):
        # -- nested anchors shouldn't be possible but easier to test than prove it can't happen --
        html_text = """<a href="http://eie.io"></a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        element = Text("bbb")
        element.metadata.link_texts = ["abc"]
        element.metadata.link_urls = ["http://abc.com"]

        e = a._link_annotate_element(element)

        assert e is element
        assert e.metadata.link_texts == ["abc", "bbb"]
        assert e.metadata.link_urls == ["http://abc.com", "http://eie.io"]

    def but_not_when_the_text_is_empty(self):
        html_text = """<a href="http://eie.io"/>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        element = Text("")

        e = a._link_annotate_element(element)

        assert e is element
        assert e.metadata.link_texts is None
        assert e.metadata.link_urls is None

    def and_not_when_there_is_no_url(self):
        html_text = """<a/>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        element = Text("zzz")

        e = a._link_annotate_element(element)

        assert e is element
        assert e.metadata.link_texts is None
        assert e.metadata.link_urls is None

    # -- ._link_text_segment() --------------------------------------------

    def it_consolidates_a_phrase_into_a_single_link_annotated_TextSegment_to_help(self):
        html_text = """<a href="http://eie.io"></a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        phrase = (
            TextSegment(
                "Otherwise you will only ",
                {
                    "emphasized_text_contents": ["Otherwise"],
                    "emphasized_text_tags": ["i"],
                },
            ),
            TextSegment(
                "see what you were expecting.\n",
                {
                    "emphasized_text_contents": "expecting",
                    "emphasized_text_tags": "b",
                },
            ),
        )

        link_text_segment = a._link_text_segment(phrase)

        assert link_text_segment == TextSegment(
            "Otherwise you will only see what you were expecting.\n",
            {
                "emphasized_text_contents": ["Otherwise", "expecting"],
                "emphasized_text_tags": ["i", "b"],
                "link_texts": ["Otherwise you will only see what you were expecting."],
                "link_urls": ["http://eie.io"],
            },
        )

    @pytest.mark.parametrize("text", ["", " \n \t "])
    def but_not_when_the_text_is_empty_or_whitespace_only(self, text: str):
        html_text = """<a href="http://eie.io"></a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        phrase = (TextSegment(text, {}), TextSegment(text, {}), TextSegment(text, {}))

        assert a._link_text_segment(phrase) is None

    def and_not_when_the_anchor_has_no_href_url(self):
        html_text = """<a>foobar</a>"""
        a = etree.fromstring(html_text, html_parser).xpath(".//a")[0]
        phrase = (TextSegment("Otherwise", {}), TextSegment(" you will", {}))

        assert a._link_text_segment(phrase) is None


class DescribeBold:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Bold`.

    The `Bold` class is used for `<b>` and `<strong>` tags and adds emphasis metadata.
    """

    def it_annotates_its_text_segment_with_bold_emphasis(self):
        b = etree.fromstring("<b>rhombus</b>", html_parser).xpath(".//b")[0]

        text_segments = b.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus"
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "b",
        }

    def and_its_children_are_also_annotated_with_bold_emphasis(self):
        b = etree.fromstring("<b>rhombus <i>pentagon</i></b>", html_parser).xpath(".//b")[0]

        text_segments = b.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus "
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "b",
        }
        text, annotation = next(text_segments)
        assert text == "pentagon"
        assert annotation == {
            "emphasized_text_contents": "pentagon",
            "emphasized_text_tags": "bi",
        }

    def but_not_its_tail(self):
        b = etree.fromstring("<b>rhombus</b> pentagon", html_parser).xpath(".//b")[0]

        text_segments = b.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus"
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "b",
        }
        text, annotation = next(text_segments)
        assert text == " pentagon"
        assert annotation == {}


class DescribeItalic:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Italic`.

    The `Italic` class is used for `<i>` and `<em>` tags and adds emphasis metadata.
    """

    def it_annotates_its_text_segment_with_italic_emphasis(self):
        i = etree.fromstring("<i>rhombus</i>", html_parser).xpath(".//i")[0]

        text_segments = i.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus"
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "i",
        }

    def and_its_children_are_also_annotated_with_italic_emphasis(self):
        em = etree.fromstring("<em>rhombus <b>pentagon</b></em>", html_parser).xpath(".//em")[0]

        text_segments = em.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus "
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "i",
        }
        text, annotation = next(text_segments)
        assert text == "pentagon"
        assert annotation == {
            "emphasized_text_contents": "pentagon",
            "emphasized_text_tags": "bi",
        }

    def but_not_its_tail(self):
        i = etree.fromstring("<i>rhombus</i> pentagon", html_parser).xpath(".//i")[0]

        text_segments = i.iter_text_segments()

        text, annotation = next(text_segments)
        assert text == "rhombus"
        assert annotation == {
            "emphasized_text_contents": "rhombus",
            "emphasized_text_tags": "i",
        }
        text, annotation = next(text_segments)
        assert text == " pentagon"
        assert annotation == {}


class DescribeLineBreak:
    """Isolated unit-test suite for `unstructured.partition.html.parser.LineBreak`.

    Used for `<br/>` elements, it's only special behavior is to add whitespace such that phrasing
    butted up tight on both sides of the `<br/>` element is not joined, like `abc<br/>def` should
    become "abc def", not "abcdef".
    """

    def it_adds_a_newline_in_its_place(self):
        cite = etree.fromstring(
            "<cite>spaceships of the<br/>Vogon Constructor Fleet</cite>", html_parser
        ).xpath(".//cite")[0]

        text_segments = cite.iter_text_segments()

        texts = [ts.text for ts in text_segments]
        assert texts == ["spaceships of the", "\n", "Vogon Constructor Fleet"]
        assert _normalize_text("".join(texts)) == "spaceships of the Vogon Constructor Fleet"


class DescribeMath:
    """Isolated unit-test suite for `unstructured.partition.html.parser.Math`.

    Used for `<math>` elements. Its text extraction is covered by the MathML tests in
    `test_partition.py`.
    """

    def it_reads_the_page_number_from_an_exported_page_wrapper(self):
        """Inline math inherits the same page number as surrounding text."""
        html = '<div data-page_number="4"><span><math><mi>x</mi></math></span></div>'
        math = etree.fromstring(html, html_parser).xpath(".//math")[0]
        assert math._page_number == 4

    @pytest.mark.parametrize("wrapper", ["{}", "<font size='2'>{}</font>", "<my-card>{}</my-card>"])
    def it_skips_mathml_that_has_no_text_representation_but_not_its_tail(self, wrapper: str):
        html = "<div>Before {} after.</div>".format(
            wrapper.format("<math><mi>x</mi><mo>=</mo><mn>2</mn></math>")
        )
        div = etree.fromstring(html, html_parser).xpath(".//div")[0]

        assert isinstance(div.xpath(".//math")[0], Math)
        assert [e.text for e in div.iter_elements()] == ["Before after."]


class DescribeRemovedPhrasing:
    """Isolated unit-test suite for `unstructured.partition.html.parser.RemovedPhrasing`.

    Used for phrasing elements like `<label>` that we want to skip, including any content they
    enclose. The tail of such an element is not skipped though.
    """

    def it_behaves_like_an_empty_element(self):
        label = etree.fromstring(
            "<div>\n"
            "  <label>Space<p>is big</p>, <b>mind-bogglingly</b> big.</label>\n"
            "  Like vastly, hugely big.\n"
            "</div>",
            html_parser,
        ).xpath(".//label")[0]

        (text_segment,) = list(label.iter_text_segments())

        assert isinstance(label, RemovedPhrasing)
        assert label.is_phrasing is True
        assert text_segment.text == "\n  Like vastly, hugely big.\n"

    @pytest.mark.parametrize(
        "html_text",
        [
            "<audio src='a.mp3'>Your browser does not support audio.</audio>",
            "<canvas>Your browser does not support canvas.</canvas>",
            "<datalist><option value='Chrome'>Chrome</option></datalist>",
            "<dialog>Subscribe to our newsletter</dialog>",
            "<dialog open>Subscribe to our newsletter</dialog>",
            "<iframe src='a.html'>Your browser does not support iframes.</iframe>",
            "<ix:header><ix:hidden><ix:nonNumeric name='dei:AmendmentFlag'>false</ix:nonNumeric>"
            "</ix:hidden></ix:header>",
            "<noembed>Your browser does not support plugins.</noembed>",
            "<noframes>Your browser does not support frames.</noframes>",
            "<object data='a.pdf'><p>Download the PDF instead.</p></object>",
            "<select><option>Alpha</option><option>Beta</option></select>",
            "<svg><title>Revenue chart</title><text>2021</text></svg>",
            "<textarea>Type your comment here</textarea>",
            "<title>Page title</title>",
            "<video src='a.mp4'>Your browser does not support video.</video>",
            "<xml><o:DocumentProperties><o:Author>Jane</o:Author></o:DocumentProperties></xml>",
        ],
    )
    def it_is_used_for_elements_whose_content_is_not_rendered_as_text(self, html_text: str):
        html = f"<div>Before {html_text} after.</div>"
        div = etree.fromstring(html, html_parser).xpath(".//div")[0]

        assert isinstance(div[0], RemovedPhrasing)
        assert [e.text for e in div.iter_elements()] == ["Before after."]

    def and_it_is_used_for_head_which_is_only_reached_when_there_is_no_body(self):
        root = etree.fromstring("<html><head><foobar>Metadata</foobar></head></html>", html_parser)

        assert isinstance(root.find("head"), RemovedPhrasing)
        assert list(root.iter_elements()) == []


# -- DEFAULT ELEMENT -----------------------------------------------------------------------------


class DescribeDefaultElement:
    """Isolated unit-test suite for `unstructured.partition.html.parser.DefaultElement`.

    Used for any element we haven't assigned a custom element-class too. This prominently includes
    any non-HTML elements that can be embedded in the HTML.

    It identifies as phrasing but it can behave as either a block-item or phrasing. Either way it is
    transparent; its text, its children, and its tail are processed as though its tags were not
    there.
    """

    # -- .is_phrasing -----------------------------------------------------

    def it_identifies_as_a_phrasing_element(self):
        foobar = etree.fromstring("<foobar>Vogon</foobar>", html_parser).xpath(".//foobar")[0]

        assert isinstance(foobar, DefaultElement)
        assert foobar.is_phrasing is True

    # -- .iter_elements() -------------------------------------------------

    def it_generates_the_elements_of_its_contents_as_a_block_item(self):
        """Only happens when it is the root, like an `<html>` element that has no `<body>`."""
        foobar = etree.fromstring(
            "<foobar>Space<p>is big</p>, <b>mind-bogglingly</b> big.</foobar>",
            html_parser,
        ).xpath(".//foobar")[0]

        texts = [e.text for e in foobar.iter_elements()]

        assert texts == ["Space", "is big", ", mind-bogglingly big."]

    # -- .iter_text_segments() --------------------------------------------

    def it_generates_text_segments_for_its_text_and_children_and_tail_when_called_like_phrasing(
        self,
    ):
        foobar = etree.fromstring(
            "<div>\n"
            "  O Deep Thought computer, he said,\n"
            "  <foobar>Vogon <b>Constructor</b> Fleet</foobar>\n"
            "  The task we have designed you to perform is this.\n"
            "  <p>We want you to tell us.... he paused,</p>\n"
            "</div>",
            html_parser,
        ).xpath(".//foobar")[0]

        assert list(foobar.iter_text_segments()) == [
            TextSegment("Vogon ", {}),
            TextSegment(
                "Constructor",
                {"emphasized_text_contents": "Constructor", "emphasized_text_tags": "b"},
            ),
            TextSegment(" Fleet", {}),
            TextSegment("\n  The task we have designed you to perform is this.\n  ", {}),
        ]

    def and_its_text_is_part_of_the_paragraph_it_appears_in(self):
        div = etree.fromstring(
            "<div>\n"
            "  O Deep Thought computer, he said,\n"
            "  <foobar>Vogon Constructor Fleet</foobar>\n"
            "  The task we have designed you to perform is this.\n"
            "  <p>We want you to tell us.... he paused,</p>\n"
            "</div>",
            html_parser,
        ).xpath(".//div")[0]

        texts = [e.text for e in div.iter_elements()]

        assert texts == [
            "O Deep Thought computer, he said, Vogon Constructor Fleet The task we have designed"
            " you to perform is this.",
            "We want you to tell us.... he paused,",
        ]

    @pytest.mark.parametrize(
        "wrapper",
        [
            "<foobar>{}</foobar>",
            "<ix:nonNumeric name='us-gaap:InventoryDisclosureTextBlock'>{}</ix:nonNumeric>",
            # -- nested unrecognized elements are each transparent --
            "<my-card><font size='2'>{}</font></my-card>",
        ],
    )
    @pytest.mark.parametrize(
        "content",
        [
            "<p>Revenue increased in 2021.</p><p>Costs were flat.</p>",
            "<h2>NOTE 4. INVENTORY</h2><p>Inventory consisted of the following:</p>",
            "<div>Inventory</div><table><tr><td>Finished goods</td><td>356,928</td></tr></table>",
            "<ul><li>Patents</li><li>Trademarks</li></ul>",
        ],
    )
    def and_block_items_inside_it_produce_the_same_elements_as_without_it(
        self, wrapper: str, content: str
    ):
        """So it can wrap whole sections, like an Inline XBRL note, as well as a few words."""
        wrapped = etree.fromstring(wrapper.format(content), html_parser).find("body")
        bare = etree.fromstring(content, html_parser).find("body")

        actual = list(wrapped.iter_elements())
        expected = list(bare.iter_elements())

        assert len(actual) == 2
        assert actual == expected
        assert [e.metadata.to_dict() for e in actual] == [e.metadata.to_dict() for e in expected]

    def and_text_around_a_block_item_inside_it_is_handled_as_inside_a_span(self):
        wrapped = etree.fromstring(
            "<div><foobar>Before<p>Inside</p>after</foobar></div>", html_parser
        )
        spanned = etree.fromstring("<div><span>Before<p>Inside</p>after</span></div>", html_parser)

        actual = list(wrapped.find("body").iter_elements())

        assert [e.text for e in actual] == ["Before", "Inside", "after"]
        assert actual == list(spanned.find("body").iter_elements())

    def and_it_neither_adds_nor_drops_annotations_of_its_contents(self):
        p = etree.fromstring(
            "<p><i>Read <foobar>the <b>bold</b> print</foobar></i> and"
            ' <foobar><a href="https://example.com">the <foobar>link</foobar></a></foobar>.</p>',
            html_parser,
        ).xpath(".//p")[0]

        (element,) = p.iter_elements()

        assert element.text == "Read the bold print and the link."
        assert element.metadata.to_dict() == {
            "emphasized_text_contents": ["Read", "the", "bold", "print"],
            "emphasized_text_tags": ["i", "i", "bi", "i"],
            "link_texts": ["the link"],
            "link_urls": ["https://example.com"],
        }
