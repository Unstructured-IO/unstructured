"""Opt-in removal of struck-through content during HTML partitioning."""

from typing import Literal

import pytest

from unstructured.partition.html import partition_html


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

    for options in ({}, {"skip_strikethrough": False}):
        elements = partition_html(text=html, html_parser_version=version, **options)
        assert [e.text for e in elements if e.text] == [expected]


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_skip_strikethrough_removes_old_values_from_table_html(
    version: Literal["v1", "v2"],
) -> None:
    """Table metadata must agree with the extracted text even when both filters are on."""
    html = (
        '<div class="Page"><header>Header</header>'
        "<table><tr><td>Fee</td><td><strike>$100</strike>$20</td></tr></table></div>"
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
def test_skip_strikethrough_precedes_chunking(version: Literal["v1", "v2"]) -> None:
    """The superseded link must also stay out of a chunk's original elements."""
    html = (
        '<div class="Page"><h1>Deadline</h1>'
        '<p>Submit within <s><a href="https://example.org/old">90 days</a></s>30 days.</p></div>'
    )

    (chunk,) = partition_html(
        text=html,
        html_parser_version=version,
        skip_strikethrough=True,
        chunking_strategy="by_title",
    )

    assert chunk.text == "Deadline\n\nSubmit within 30 days."
    assert chunk.metadata.orig_elements
    for original in chunk.metadata.orig_elements:
        assert not original.metadata.link_urls
        assert "example.org/old" not in (original.metadata.text_as_html or "")


def test_skip_strikethrough_removes_the_only_page_in_v2() -> None:
    """A page entirely inside a deleted passage leaves no elements to extract."""
    html = '<del><div class="Page"><p>Withdrawn</p></div></del>'

    assert partition_html(text=html, html_parser_version="v2", skip_strikethrough=True) == []
