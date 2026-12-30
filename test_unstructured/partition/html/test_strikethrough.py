"""Opt-in removal of struck-through content during HTML partitioning."""

from collections.abc import Iterator
from typing import Literal

import pytest
from bs4 import Tag

from unstructured.partition.html import partition_html
from unstructured.partition.html.transformations import remove_tags_from_html_content


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_skip_strikethrough_keeps_the_replacement_text(version: Literal["v1", "v2"]) -> None:
    """Nested tags are removed with their contents, but text following them survives."""
    html = (
        '<div class="Page"><p>File within <S><b>90</b> <strike>business</strike></S>30 days.'
        " <strike>Mail it.</strike><del>Fax it.</del>Apply online.</p></div>"
    )

    elements = partition_html(text=html, html_parser_version=version, skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["File within 30 days. Apply online."]


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_strikethrough_is_opt_in(version: Literal["v1", "v2"]) -> None:
    """Keep both parsers' existing behavior, including v1's removal of deleted text."""
    html = '<div class="Page"><p><s>Old</s> <strike>fee</strike> <del>deleted</del> due</p></div>'
    expected = "Old fee due" if version == "v1" else "Old fee deleted due"

    for elements in (
        partition_html(text=html, html_parser_version=version),
        partition_html(text=html, html_parser_version=version, skip_strikethrough=False),
    ):
        assert [e.text for e in elements if e.text] == [expected]


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    "withdrawn",
    [
        "<s><p>File within 90 days.</p></s>",
        "<strike><p>File within 90 days.</p></strike>",
        "<s><b><p>File within 90 days.</p></b></s>",
    ],
)
def test_skip_strikethrough_removes_wrapped_paragraphs(
    version: Literal["v1", "v2"], withdrawn: str
) -> None:
    """A paragraph can implicitly close the strikethrough tag when parsed by lxml."""
    html = f'<div class="Page">{withdrawn}<p>File within 30 days.</p></div>'

    elements = partition_html(text=html, html_parser_version=version, skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["File within 30 days."]


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_skip_strikethrough_preserves_tag_names_in_attributes(version: Literal["v1", "v2"]) -> None:
    """Only actual tags should be removed, even with a struck paragraph in the same input."""
    html = (
        '<div class="Page"><s><p>Withdrawn</p></s>'
        '<img alt="See <strike> markup." src="example.png"/></div>'
    )

    elements = partition_html(text=html, html_parser_version=version, skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["See <strike> markup."]


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("fee", ["<strike>$100</strike>$20", "<s><p>$100</p></s><p>$20</p>"])
def test_skip_strikethrough_removes_old_values_from_table_html(
    version: Literal["v1", "v2"],
    fee: str,
) -> None:
    """Table metadata must agree with the extracted text even when both filters are on."""
    html = (
        '<div class="Page"><header>Header</header>'
        f"<table><tr><td>Fee</td><td>{fee}</td></tr></table></div>"
    )

    elements = partition_html(
        text=html,
        html_parser_version=version,
        skip_headers_and_footers=True,
        skip_strikethrough=True,
    )

    assert [e.text for e in elements if e.text] == ["Fee $20"]
    table = next(e for e in elements if e.category == "Table")
    table_html = table.metadata.text_as_html or ""
    assert "$20" in table_html
    assert "$100" not in table_html


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    "withdrawn",
    [
        '<s><a href="https://example.org/old">90 days</a></s>',
        '<a href="https://example.org/old"><s>90 days</s></a>',
        '<a href="https://example.org/old"><b><s>90 days</s></b></a>',
        '<a href="https://example.org/old"><span class="old"><strike>90 days</strike></span></a>',
        '<a href="https://example.org/old"><font><i><del>90 days</del></i></font></a>',
    ],
)
def test_skip_strikethrough_precedes_chunking(version: Literal["v1", "v2"], withdrawn: str) -> None:
    """The superseded link must also stay out of a chunk's original elements."""
    html = f'<div class="Page"><h1>Deadline</h1><p>Submit within {withdrawn}30 days.</p></div>'

    (chunk,) = partition_html(
        text=html,
        html_parser_version=version,
        skip_strikethrough=True,
        chunking_strategy="by_title",
    )

    assert chunk.text == "Deadline\n\nSubmit within 30 days."
    assert chunk.metadata.orig_elements
    assert [e.text for e in chunk.metadata.orig_elements if e.text] == [
        "Deadline",
        "Submit within 30 days.",
    ]
    for original in chunk.metadata.orig_elements:
        assert not original.metadata.link_urls
        assert "example.org/old" not in (original.metadata.text_as_html or "")


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    "withdrawn",
    [" <s>old</s> ", "<span> <del>old</del> </span>", "<b><s>old</s></b> <strike>fee</strike>"],
)
def test_empty_link_keeps_the_word_boundary(version: Literal["v1", "v2"], withdrawn: str) -> None:
    """The only space separating two words can be inside the obsolete link."""
    html = f'<div class="Page"><p>Submit<a href="old">{withdrawn}</a>today.</p></div>'

    elements = partition_html(text=html, html_parser_version=version, skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["Submit today."]
    assert all('href="old"' not in (e.metadata.text_as_html or "") for e in elements)


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("Submit", ", then continue.", "Submit, then continue."),
        ("Submit", "!", "Submit!"),
        ("Submit (", "today).", "Submit (today)."),
        ("Submit<!-- -->", "today.", "Submit today."),
        ("Submit", "<!-- -->today.", "Submit today."),
        ("Submit<!-- left -->", "<!-- right -->today.", "Submit today."),
        ("Submit<!-- -->", "<!-- -->, then continue.", "Submit, then continue."),
        ("Submit<span><b>", "</b></span>today.", "Submit today."),
        ("Submit<span>", "</span>today.", "Submit today."),
        ("Submit<span><b>", "</b></span>, then continue.", "Submit, then continue."),
        ("<b>Submit</b><!-- -->", "<!-- --><i>today.</i>", "Submit today."),
        ("Submit,", "then continue.", "Submit, then continue."),
        ("“Submit", "” today.", "“Submit” today."),
        ("<code>Submit</code>", "today.", "Submit today."),
    ],
)
def test_empty_link_uses_visible_text_on_both_sides(
    version: Literal["v1", "v2"], before: str, after: str, expected: str
) -> None:
    """Comments and inline markup do not separate words or require a space before punctuation."""
    link = '<a href="old"> <span><b><s>old</s></b></span> </a>'
    html = f'<div class="Page"><p>{before}{link}{after}</p></div>'

    elements = partition_html(text=html, html_parser_version=version, skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == [expected]
    assert all('href="old"' not in (e.metadata.text_as_html or "") for e in elements)


@pytest.mark.parametrize(
    ("before", "after", "separator"),
    [
        ("<b>Submit</b>", "<i>, then continue.</i>", ""),
        ("<b>Submit </b>", "<!-- -->today.", ""),
        ("Submit<!-- -->", "<em> today.</em>", ""),
        ("Submit", "<br/>today.", ""),
        ("", "Submit", ""),
        ("Submit", "", ""),
        ("Submit", "today", " "),
    ],
)
def test_only_one_separator_between_visible_words(before: str, after: str, separator: str) -> None:
    """Do not add spaces at the ends of a run, around a line break or next to existing spaces."""
    links = '<a href="old"> <s>x</s> </a>' * 3
    result = remove_tags_from_html_content(before + links + after, ["s"])
    assert result == before + separator + after


def test_filter_leaves_other_empty_links_alone() -> None:
    """A named anchor without a struck descendant can still be a navigation target."""
    anchor = '<a id="target"></a>'
    html = f'Submit{anchor}<a href="old"> <s>old</s> </a>today.'

    assert remove_tags_from_html_content(html, ["s"]) == f"Submit{anchor} today."


def test_identical_struck_links_do_not_add_extra_spaces() -> None:
    """Whitespace next to a link already separates the words on that side."""
    link = '<a href="old"> <b><s>old</s></b> </a>'
    html = f'<div class="Page"><p>Submit {link}by{link} Friday.</p></div>'

    elements = partition_html(text=html, html_parser_version="v2", skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["Submit by Friday."]
    assert all('href="old"' not in (e.metadata.text_as_html or "") for e in elements)


@pytest.mark.parametrize(
    "replacement",
    ["30 days", "<b>30 days</b>", '<img alt="30 days"/>', '<b><img alt="30 days"/></b>'],
)
def test_skip_strikethrough_keeps_links_that_still_have_content(replacement: str) -> None:
    """A link containing text or another tag after filtering still belongs in the HTML."""
    html = (
        '<div class="Page"><p>Submit within '
        f'<a href="https://example.org/new"><s>90 days</s>{replacement}</a></p></div>'
    )

    elements = partition_html(text=html, html_parser_version="v2", skip_strikethrough=True)

    assert [e.text for e in elements if e.text] == ["Submit within 30 days"]
    assert any("example.org/new" in (e.metadata.text_as_html or "") for e in elements)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_skip_strikethrough_removes_the_only_page(version: Literal["v1", "v2"]) -> None:
    """A page entirely inside a deleted passage leaves no elements to extract."""
    html = '<del><div class="Page"><p>Withdrawn</p></div></del>'

    assert partition_html(text=html, html_parser_version=version, skip_strikethrough=True) == []


@pytest.mark.parametrize("linked", [False, True])
def test_struck_passages_visit_shared_ancestors_once(
    linked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding a link (or its absence) should take work linear in depth plus passage count."""
    depth, count = 80, 100
    html = "<span>" * depth + "<b><s>old</s></b>" * count + "</span>" * depth
    if linked:
        html = f'<a href="old">{html}</a>'

    visits = 0
    parents = Tag.parents

    def counted_parents(tag: Tag) -> Iterator[Tag]:
        """Count ancestor visits independently of execution speed."""
        nonlocal visits
        for parent in parents.__get__(tag):
            visits += 1
            yield parent

    monkeypatch.setattr(Tag, "parents", property(counted_parents))
    result = remove_tags_from_html_content(html, ["s"])

    assert result == ("" if linked else html.replace("<s>old</s>", ""))
    assert visits <= 3 * (depth + count)


@pytest.mark.parametrize(
    "links",
    [
        '<a href="outer"><s>x</s><a href="inner"><s>y</s></a></a>',
        '<a href="outer"><a href="inner"><s>y</s></a><s>x</s></a>',
        '<a href="outer"><span><a href="inner"><s>y</s></a></span></a>',
    ],
)
def test_empty_nested_links_are_removed_from_the_inside_out(links: str) -> None:
    assert remove_tags_from_html_content(links, ["s"]) == ""


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (" ", " "),
        ("", ""),
        ("<!-- comment -->", ""),
        ("<b>new</b>", '<a href="outer"><a href="inner"><b>new</b></a></a>'),
        ('<img src="x"/>', '<a href="outer"><a href="inner"><img src="x"/></a></a>'),
    ],
)
def test_nested_links_keep_content_and_word_boundaries(remaining: str, expected: str) -> None:
    html = f'Submit<a href="outer"><s>x</s><a href="inner"><s>y</s>{remaining}</a></a>today'
    assert remove_tags_from_html_content(html, ["s"]) == f"Submit{expected}today"


@pytest.mark.parametrize(("depth", "count"), [(80, 100), (160, 200)])
def test_affected_links_do_not_rescan_nested_content(
    depth: int, count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count the direct child scans as well as BeautifulSoup's descendant searches."""
    html = '<a href="keep"><s>old</s>' * depth + "<b>text</b>" * count + "</a>" * depth
    visits = child_visits = 0
    descendants = Tag.descendants
    children = Tag.children

    def counted_children(tag: Tag) -> Iterator[object]:
        nonlocal child_visits
        for child in children.__get__(tag):
            child_visits += 1
            yield child

    def counted_descendants(tag: Tag) -> Iterator[object]:
        nonlocal visits
        for child in descendants.__get__(tag):
            visits += 1
            yield child

    monkeypatch.setattr(Tag, "descendants", property(counted_descendants))
    monkeypatch.setattr(Tag, "children", property(counted_children))
    result = remove_tags_from_html_content(html, ["s"])

    assert result == html.replace("<s>old</s>", "")
    size = 3 * depth + 2 * count
    assert visits <= 4 * size
    assert 0 < child_visits <= size
