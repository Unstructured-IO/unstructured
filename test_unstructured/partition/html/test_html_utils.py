import pytest

from unstructured.partition.html.transformations import (
    remove_empty_divs_from_html_content,
    remove_empty_tags_from_html_content,
    remove_headers_and_footers_from_html_content,
)


def test_removing_headers_and_footers_keeps_strikethrough() -> None:
    """The standalone header and footer filter leaves other tags alone."""
    html = "<header>Title</header><s>Previous wording</s><footer>Page 1</footer>"

    assert remove_headers_and_footers_from_html_content(html) == "<s>Previous wording</s>"


@pytest.mark.parametrize(
    ("html_content, expected_output"),  # noqa PT006
    [
        ("<div></div>", ""),
        ("<div><p></p></div>", "<div></div>"),
        ("<div><input/></div>", "<div><input/></div>"),
        ("<div><br/></div>", "<div><br/></div>"),
        ('<div><p id="1"></p></div>', '<div><p id="1"></p></div>'),
        ("<div><p>Content</p></div>", "<div><p>Content</p></div>"),
        ("<div><p> </p></div>", "<div></div>"),
        ("<div><p></p><span></span></div>", "<div></div>"),
        ("<div><p>Content</p><span></span></div>", "<div><p>Content</p></div>"),
        ("<div><p>Content</p><span> </span></div>", "<div><p>Content</p></div>"),
        (
            "<div><p>Content</p><span>Text</span></div>",
            "<div><p>Content</p><span>Text</span></div>",
        ),
    ],
)
def test_removes_empty_tags(html_content, expected_output):
    assert remove_empty_tags_from_html_content(html_content) == expected_output


@pytest.mark.parametrize(
    ("html_content", "expected_output"),
    [
        ("one<p></p>two", "one two"),
        ("one<p> </p>two", "one two"),
        ("one<p></p><h2></h2>two", "one two"),
        ("one <p></p>two", "one two"),
        # -- an empty span next to the block is dropped too --
        ("one<p></p><span></span>two", "one two"),
        ("one<span></span><p></p>two", "one two"),
        # -- a span is inline, so it does not separate words --
        ("one<span></span>two", "onetwo"),
    ],
)
def test_removing_an_empty_block_keeps_the_text_around_it_apart(html_content, expected_output):
    assert remove_empty_tags_from_html_content(html_content) == expected_output


@pytest.mark.parametrize(
    ("html_content", "expected_output"),
    [
        ("<div>one</div><div>two</div>", "one two"),
        ("<div><div>one</div></div><div>two</div>", "one two"),
        ("one<div>two</div>three", "one two three"),
        ("one<div></div>two", "one two"),
        ("<div>one</div><!-- note --><div>two</div>", "one two"),
        ("<div>one<!-- note --></div><div>two</div>", "one two"),
        ("one<div><!-- note --></div>two", "one two"),
        # -- empty spans are dropped later, so they don't keep the text apart --
        ("<div>one<span></span></div><div>two</div>", "one<span></span> two"),
        ("<div>one</div><div><span></span>two</div>", "one <span></span>two"),
        ("<div>one</div><span></span><div>two</div>", "one <span></span>two"),
        ("one<div><span></span></div>two", "one <span></span>two"),
        ("<div>one<span>x</span></div><div>two</div>", "one<span>x</span>two"),
        # -- existing whitespace is enough --
        ("<div>one</div>\n<div>two</div>", "one\ntwo"),
        ("<div>one </div><div>two</div>", "one two"),
        # -- a neighbouring tag already keeps the text apart --
        ("<div>one</div><p>two</p>", "one<p>two</p>"),
        # -- a div with attributes is kept --
        ('<div id="1">one</div><div>two</div>', '<div id="1">one</div>two'),
    ],
)
def test_unwrapping_divs_keeps_their_text_apart(html_content, expected_output):
    assert remove_empty_divs_from_html_content(html_content) == expected_output
