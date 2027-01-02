from __future__ import annotations

import io
import pathlib
import re
import time
from email.message import EmailMessage
from typing import Any
from unittest.mock import PropertyMock, patch

import markdown
import pytest
from markdown import Markdown
from markdown.blockprocessors import BlockProcessor, ReferenceProcessor, UListProcessor
from markdown.extensions import Extension
from markdown.extensions.fenced_code import FencedCodeExtension
from oxmsg.attachment import Attachment
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    assert_round_trips_through_JSON,
    example_doc_path,
    http_response,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import ElementType, Title
from unstructured.partition.auto import partition
from unstructured.partition.email import partition_email
from unstructured.partition.html import partition_html
from unstructured.partition.md import _RawHtmlAutolinks, partition_md
from unstructured.partition.msg import partition_msg
from unstructured.partition.utils.constants import UNSTRUCTURED_INCLUDE_DEBUG_METADATA


@pytest.mark.parametrize("tag", ["details", "div", "section", "blockquote"])
@pytest.mark.parametrize(
    ("source", "visible", "target"),
    [
        ("<team@example.com>", "team@example.com", "mailto:team@example.com"),
        ("<<team@example.com>>", "<team@example.com>", "mailto:team@example.com"),
        (
            "<https://example.com/?a=1&b=2>",
            "https://example.com/?a=1&b=2",
            "https://example.com/?a=1&b=2",
        ),
    ],
)
def test_partition_md_recovers_autolinks_in_raw_html(tag, source, visible, target):
    text = f"<{tag}>\n\nSupport {source} today\n\n</{tag}>"

    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements] == [f"Support {visible} today"]
    assert elements[0].metadata.link_urls == [target]
    assert elements[0].metadata.link_texts == [visible.strip("<>")]


@pytest.mark.parametrize("entry", ["filename", "file", "url"])
@pytest.mark.parametrize("auto", [False, True], ids=["md", "auto"])
def test_partition_md_recovers_autolinks_from_each_input(entry, auto, tmp_path, mocker):
    source = (
        b"<details>\n<summary>Contacts</summary>\n\nSupport <team@example.com> today\n</details>"
    )
    if entry == "filename":
        path = tmp_path / "contact.md"
        path.write_bytes(source)
        kwargs = {"filename": str(path)}
    elif entry == "file":
        kwargs = {"file": io.BytesIO(source), "metadata_filename": "contact.md"}
    else:
        module = "auto" if auto else "md"
        mocker.patch(
            f"unstructured.partition.{module}.safe_get",
            return_value=http_response(source, "text/markdown"),
        )
        kwargs = {"url": "https://example.com/contact.md"}

    load = partition if auto else partition_md
    title, contact = load(**kwargs, languages=[""])

    assert title.text == "Contacts"
    assert contact.text == "Support team@example.com today"
    assert contact.metadata.link_urls == ["mailto:team@example.com"]


def test_partition_md_preserves_code_and_explicit_html_around_autolinks():
    literal = """    <!-- Hidden
<comment@example.com> -->
    <p title="literal
<multiline-attribute@example.com>">Attribute example</p>
<p title="literal > <attribute@example.com>"><b>Bold</b>
<a href="https://example.org">existing <anchor@example.com> link</a></p>
<pre><code>&lt;html-code@example.com&gt;</code></pre>

```text
<fenced@example.com>
```

    <indented@example.com>

Literal `<inline@example.com>` here.
"""
    prefix = "Outside <outside@example.com>.\n\n"
    suffix = "\n\nAfter <https://example.com/after>."
    text = f"{prefix}<details>\n<summary>Contacts</summary>\n\n{literal}\n</details>{suffix}"
    expected = partition_md(text=text, languages=[""])
    with_contact = text.replace("</details>", "<p>Support <team@example.com> today</p>\n</details>")

    actual = partition_md(text=with_contact, languages=[""])

    assert actual[-2].metadata.link_urls == ["mailto:team@example.com"]
    assert [url for e in expected for url in e.metadata.link_urls or []] == [
        "mailto:outside@example.com",
        "https://example.org",
        "https://example.com/after",
    ]
    assert {"<html-code@example.com>", "<fenced@example.com>"} <= {e.text for e in expected}
    assert [(type(e), e.text, e.metadata.to_dict()) for e in [*actual[:-2], actual[-1]]] == [
        (type(e), e.text, e.metadata.to_dict()) for e in expected
    ]


@pytest.mark.parametrize(
    "protected",
    [
        '<a href="https://example.org"><!-- </a> --><team@example.com></a>',
        "<kbd><kbd>inner</kbd><team@example.com></kbd>",
        "<pre><code>inner</code><https://example.org></pre>",
    ],
)
def test_raw_html_autolinks_respect_protected_context(protected):
    """Only recover the link after the outermost protected element."""
    block = f"<div>{protected} <out@example.com></div>"
    md = markdown.Markdown()
    md.htmlStash.store(block)
    _RawHtmlAutolinks(md).run([])
    assert md.htmlStash.rawHtmlBlocks == [
        f'<div>{protected} <a href="mailto:out@example.com">out@example.com</a></div>'
    ]


@pytest.mark.parametrize(
    "content",
    [
        '`<a href="https://example.org">label` <team@example.com></a>',
        '<a href="https://example.org">`label</a> <team@example.com>`',
        '`<span title="`">label</span> <team@example.com>`',
        "`<!-- ` --> <team@example.com>`",
    ],
    ids=["opening-tag", "closing-tag", "attribute", "comment"],
)
def test_partition_md_tracks_html_inside_code_spans(content):
    elements = partition_md(text=f"<div>{content} <out@example.com></div>", languages=[""])

    expected = ["https://example.org"] if "<a " in content else []
    assert [url for e in elements for url in e.metadata.link_urls or []] == [
        *expected,
        "mailto:out@example.com",
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<xmp><team@example.com></xmp>", "before <team@example.com> after"),
        (
            "<plaintext>raw</plaintext> <team@example.com>",
            "before raw</plaintext> <team@example.com> after</div>",
        ),
    ],
)
def test_partition_md_preserves_literal_autolink_text(content, expected):
    (element,) = partition_md(text=f"<div>before {content} after</div>", languages=[""])

    assert element.text == expected
    assert element.metadata.link_urls is None


@pytest.mark.parametrize("tag", ["iframe", "noembed", "noframes", "title"])
def test_partition_md_ignores_literal_anchor_end_tags(tag):
    text = (
        f'<div><a href="https://example.org">label <{tag}></a></{tag}> '
        "<team@example.com> more</a></div>"
    )

    (element,) = partition_md(text=text, languages=[""])

    assert element.text == "label more"
    assert element.metadata.link_urls == ["https://example.org"]
    assert element.metadata.link_texts == ["label more"]


def test_partition_md_tracks_anchor_after_backslash():
    text = r'<div>\<a href="https://example.org">label <team@example.com> more</a></div>'

    (element,) = partition_md(text=text, languages=[""])

    assert element.text == r"\label more"
    assert element.metadata.link_urls == ["https://example.org"]
    assert element.metadata.link_texts == ["label more"]


@pytest.mark.parametrize(
    ("source", "urls"),
    [(r"\<x@example.com>", None), (r"\\<x@example.com>", ["mailto:x@example.com"])],
)
def test_partition_md_respects_backslash_parity_before_autolinks(source, urls):
    (element,) = partition_md(text=f"<div>before {source} after</div>", languages=[""])

    assert element.metadata.link_urls == urls


def test_partition_md_ignores_backticks_in_literal_html_code():
    elements = partition_md(text="<div><code>`</code> <out@example.com> `</div>", languages=[""])

    assert [url for e in elements for url in e.metadata.link_urls or []] == [
        "mailto:out@example.com"
    ]


def test_raw_html_autolinks_bound_line_searches_on_one_line():
    class Block(str):
        searched = 0

        def rfind(self, sub, start=0, end=None):
            self.searched += (len(self) if end is None else end) - start
            return super().rfind(sub, start, end)

    block = Block("<div>" + "<a@b.co> " * 4096 + "</div>")
    result = _RawHtmlAutolinks(markdown.Markdown())._recover(block)

    assert result.count("mailto:a@b.co") == 4096
    assert block.searched <= len(block)


def test_raw_html_autolinks_scale_with_unmatched_backticks(monkeypatch):
    """Visit each distinct run once in a single forward token scan."""
    processor = _RawHtmlAutolinks(markdown.Markdown())
    tokens = processor._TOKENS

    class CountingTokens:
        scans = 0

        def finditer(self, block):
            self.scans += 1
            for match in tokens.finditer(block):
                if match["ticks"]:
                    widths.append(len(match["ticks"]))
                yield match

    for count in (48, 192):
        widths = []
        counter = CountingTokens()
        monkeypatch.setattr(processor, "_TOKENS", counter)
        runs = " ".join("`" * n for n in range(1, count + 1))
        block = f"<div>text {runs} <team@example.com></div>"

        result = processor._recover(block)

        assert counter.scans == 1
        assert widths == list(range(1, count + 1))
        assert result == block.replace(
            "<team@example.com>", '<a href="mailto:team@example.com">team@example.com</a>'
        )


@pytest.mark.parametrize("ch", ["`", "~"])
def test_raw_html_autolinks_scan_a_long_fence_run_once(ch: str):
    """A run with no newline after it is not retried at every shorter length."""
    block = "<div>\n" + ch * 200_000 + "</div>"
    processor = _RawHtmlAutolinks(markdown.Markdown())

    start = time.perf_counter()
    result = processor._recover(block)

    assert result == block
    assert time.perf_counter() - start < 2


def test_raw_html_autolinks_skip_matching_backtick_runs():
    """A shorter run inside a code span does not end it."""
    code = "``x ` <hidden@example.org>``"
    md = markdown.Markdown()
    md.htmlStash.store(f"<div>```` unmatched {code} <out@example.com></div>")
    _RawHtmlAutolinks(md).run([])
    assert md.htmlStash.rawHtmlBlocks == [
        f'<div>```` unmatched {code} <a href="mailto:out@example.com">out@example.com</a></div>'
    ]


@pytest.mark.parametrize("prefix", ["", "> "])
@pytest.mark.parametrize("marker", ["~~~", "````"])
def test_partition_md_does_not_recover_autolinks_from_fences_left_in_raw_html(prefix, marker):
    text = (
        "<details>\n\n"
        f"{prefix}{marker}js title=example\n{prefix}<code@example.com>\n{prefix}{marker}\n\n"
        "<p>Support <team@example.com> today</p>\n</details>"
    )

    elements = partition_md(text=text, languages=[""], extensions=[])

    assert [url for e in elements for url in e.metadata.link_urls or []] == [
        "mailto:team@example.com"
    ]


def test_partition_md_tracks_anchor_opened_inside_raw_html_fence():
    """The existing link still includes the text after the fence."""
    text = (
        "<div>\n"
        " ```html\n"
        '<a href="https://example.org">label\n'
        " ```\n"
        "<team@example.com> more</a>\n"
        "</div>"
    )

    (element,) = partition_md(text=text, languages=[""])

    assert element.metadata.link_urls == ["https://example.org"]
    assert element.metadata.link_texts == ["label ``` more"]


def test_partition_md_recovers_autolink_after_balanced_anchor_in_raw_html_fence():
    """Only the address after the fence becomes a link."""
    text = (
        "<div>\n"
        " ```html\n"
        '<a href="https://example.org">label</a> <hidden@example.com> `\n'
        " ```\n"
        "<team@example.com> `\n"
        "</div>"
    )

    (element,) = partition_md(text=text, languages=[""])

    assert element.metadata.link_urls == ["https://example.org", "mailto:team@example.com"]
    assert element.metadata.link_texts == ["label", "team@example.com"]


@pytest.mark.parametrize("kind", ["eml", "msg"])
def test_partition_md_recovers_autolinks_in_mail_attachments(kind, mocker):
    source = b"<details>\n\nSupport <team@example.com> today\n\n</details>"
    if kind == "eml":
        message = EmailMessage()
        message.set_content("Contact information attached.")
        message.add_attachment(source, maintype="text", subtype="markdown", filename="contact.md")
        elements = partition_email(file=io.BytesIO(message.as_bytes()), process_attachments=True)
    else:
        mocker.patch.object(
            Attachment, "file_name", new_callable=PropertyMock, return_value="contact.md"
        )
        mocker.patch.object(
            Attachment, "file_bytes", new_callable=PropertyMock, return_value=source
        )
        elements = partition_msg(
            example_doc_path("fake-email-attachment.msg"), process_attachments=True
        )

    (contact,) = [e for e in elements if e.metadata.filename == "contact.md"]
    assert contact.text == "Support team@example.com today"
    assert contact.metadata.link_urls == ["mailto:team@example.com"]


@pytest.mark.parametrize("marker", ["1.", "-"])
@pytest.mark.parametrize("separator", ["\n", "\n\n"])
def test_partition_md_recognizes_loose_and_tight_lists(marker: str, separator: str):
    text = separator.join(f"{marker} list item {word}." for word in ["one", "two", "three"])

    elements = partition_md(text=text, languages=[""])

    assert [e.category for e in elements] == ["ListItem"] * 3
    assert [e.text for e in elements] == [f"list item {word}." for word in ["one", "two", "three"]]
    assert [e.metadata.category_depth for e in elements] == [1, 1, 1]


@pytest.mark.parametrize("marker", ["-", "*", "+", "1."])
def test_partition_md_recognizes_a_list_right_after_a_line_of_text(marker: str):
    # -- see #3280, CommonMark and GitHub do not need a blank line before the list --
    text = f"My list\n{marker} item one\n{marker} item two\n\nThis is text after the list."

    elements = partition_md(text=text, languages=[""])

    assert [(e.category, e.text) for e in elements[1:]] == [
        ("ListItem", "item one"),
        ("ListItem", "item two"),
        ("NarrativeText", "This is text after the list."),
    ]
    assert elements[0].text == "My list"
    assert elements[0].category != "ListItem"


@pytest.mark.parametrize(
    "table",
    ["| Item | Price |\n|------|-------|\n| Tea | 3 |", "Item | Price\n---- | -----\nTea | 3"],
    ids=["borders", "no-borders"],
)
def test_partition_md_recognizes_a_table_right_after_a_line_of_text(table: str):
    intro, table_element = partition_md(text=f"Prices this week:\n{table}")

    assert intro.text == "Prices this week:"
    assert table_element.category == "Table"
    assert table_element.metadata.text_as_html == (
        "<table><thead><tr><th>Item</th><th>Price</th></tr></thead>"
        "<tbody><tr><td>Tea</td><td>3</td></tr></tbody></table>"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1) Wash\n2) Cut\n3) Eat", [("Wash", 1), ("Cut", 1), ("Eat", 1)]),
        ("1) Wash\n\n2) Cut", [("Wash", 1), ("Cut", 1)]),
        ("1) Wash\n   twice\n2) Cut", [("Wash twice", 1), ("Cut", 1)]),
        ("   1) Wash\n   2) Cut", [("Wash", 1), ("Cut", 1)]),
        (
            "1) Food\n   1) Wash\n   2) Cut\n2) Drink",
            [("Food", 1), ("Wash", 2), ("Cut", 2), ("Drink", 1)],
        ),
        ("1) Wash\n    - the pan\n2) Cut", [("Wash", 1), ("the pan", 2), ("Cut", 1)]),
        (
            "- Food\n    1) Wash\n    2) Cut\n- Drink",
            [("Food", 1), ("Wash", 2), ("Cut", 2), ("Drink", 1)],
        ),
        ("1. Food\n    1) Wash\n    2) Cut", [("Food", 1), ("Wash", 2), ("Cut", 2)]),
    ],
)
def test_partition_md_recognizes_a_numbered_list_with_parentheses(
    text: str, expected: list[tuple[str, int]]
):
    elements = partition_md(text=text, languages=[""])

    assert {e.category for e in elements} == {"ListItem"}
    assert [(e.text, e.metadata.category_depth) for e in elements] == expected


@pytest.mark.parametrize("intro", ["", "Hotels:\n"])
def test_partition_md_keeps_a_wrapped_year_in_a_parenthesis_list(intro: str):
    text = intro + "1) The hotel (finished in\n   2024) has nine floors.\n2) Next"
    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements if e.category == "ListItem"] == [
        "The hotel (finished in 2024) has nine floors.",
        "Next",
    ]


@pytest.mark.parametrize("intro", ["", "Menu:\n"])
def test_partition_md_keeps_a_wrapped_year_in_a_nested_parenthesis_list(intro: str):
    text = (
        intro + "1) Food\n   1) The hotel (finished in\n"
        "      2024) has nine floors.\n   2) Next\n2) Drink"
    )
    elements = partition_md(text=text, languages=[""])

    assert [(e.text, e.metadata.category_depth) for e in elements if e.category == "ListItem"] == [
        ("Food", 1),
        ("The hotel (finished in 2024) has nine floors.", 2),
        ("Next", 2),
        ("Drink", 1),
    ]


def test_partition_md_recognizes_a_numbered_list_with_parentheses_after_a_line_of_text():
    intro, *items = partition_md(text="Steps:\n1) Wash\n2) Eat", languages=[""])

    assert intro.text == "Steps:"
    assert [(e.category, e.text) for e in items] == [("ListItem", "Wash"), ("ListItem", "Eat")]


@pytest.mark.parametrize(
    "text",
    [
        "The hotel (finished in\n2024) has nine floors.",
        "- The hotel (finished in\n  2024) has nine floors.",
        "1. The hotel (finished in\n    2024) has nine floors.",
    ],
)
def test_partition_md_keeps_a_wrapped_line_that_starts_with_a_number_and_a_parenthesis(text: str):
    (element,) = partition_md(text=text, languages=[""])

    assert element.text == "The hotel (finished in 2024) has nine floors."


@pytest.mark.parametrize("intro", ["", "Summary:\n"])
@pytest.mark.parametrize("number", ["1", "2"])
@pytest.mark.parametrize("indent", ["", " ", "  ", "   ", "    "])
def test_partition_md_preserves_a_table_after_a_parenthesis_list(
    intro: str, number: str, indent: str
):
    table_text = "\n".join(
        indent + row for row in ["| Metric | Value |", "| --- | --- |", "| A | 1 |"]
    )
    text = intro + f"{number}) Results\n{table_text}"
    *before, table = partition_md(text=text, languages=[""])

    assert before[-1].text.endswith("Results")
    assert table.category == "Table"
    assert table.metadata.text_as_html == (
        "<table><thead><tr><th>Metric</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>A</td><td>1</td></tr></tbody></table>"
    )


@pytest.mark.parametrize("intro", ["", "Steps:\n"])
@pytest.mark.parametrize(
    ("indent", "depth"), [("", 1), (" ", 1), ("  ", 1), ("   ", 2), ("    ", 2)]
)
def test_partition_md_preserves_a_dot_list_after_a_parenthesis_item(
    intro: str, indent: str, depth: int
):
    text = intro + f"1) Setup\n{indent}1. Install\n{indent}2. Run"
    elements = partition_md(text=text, languages=[""])

    assert [(e.text, e.metadata.category_depth) for e in elements if e.category == "ListItem"] == [
        ("Setup", 1),
        ("Install", depth),
        ("Run", depth),
    ]


@pytest.mark.parametrize("body", ["1. [docs]: https://example.com", "~~~\n1. step\n~~~"])
def test_parenthesis_list_does_not_split_definitions_or_code(body: str):
    elements = partition_md(text="1) See\n" + body, extensions=["tables"], languages=[""])

    assert "1. " in " ".join(e.text for e in elements)
    assert len([e for e in elements if e.category == "ListItem"]) == 1


@pytest.mark.parametrize("prefix", ["See\n- ", "See\n1. ", "1) See\n1. "])
def test_partition_md_keeps_a_wrapped_link_definition_in_an_apparent_list(prefix: str):
    elements = partition_md(
        text=prefix + "[the user\n  guide]: https://example.com", languages=[""]
    )

    assert len(elements) == 1
    assert "[the user guide]: https://example.com" in elements[0].text


@pytest.mark.parametrize("intro", ["", "Summary:\n"])
@pytest.mark.parametrize("indent", ["   ", "    "])
def test_partition_md_ends_a_table_before_the_next_parenthesis_item(intro: str, indent: str):
    table = "\n".join(indent + row for row in ["| A | B |", "| - | - |", "| 1 | 2 |"])
    elements = partition_md(text=intro + f"1) Results\n{table}\n2) Next\n", languages=[""])

    assert [(e.category, e.text) for e in elements[-3:]] == [
        ("ListItem", "Results"),
        ("Table", "A B 1 2"),
        ("ListItem", "Next"),
    ]


def test_blank_line_separates_a_list_item_with_a_pipe_from_a_table():
    elements = partition_md(
        text="1) Schedule\n| Step | Owner |\n| --- | --- |\n1) Wash | Ann\n\n2) Use a | b",
        languages=[""],
    )

    assert [(e.category, e.text) for e in elements[-2:]] == [
        ("Table", "Step Owner 1) Wash Ann"),
        ("ListItem", "Use a | b"),
    ]


@pytest.mark.parametrize("intro", ["", "Tasks:\n"])
@pytest.mark.parametrize("indent", ["", " ", "  ", "   ", "    "])
@pytest.mark.parametrize(
    "header", [("Step | Owner", "--- | ---"), ("| Step | Owner |", "| --- | --- |")]
)
def test_partition_md_keeps_numbered_cells_in_a_table(
    intro: str, indent: str, header: tuple[str, str]
):
    rows = [*header, "1) Wash | Ann", "2) Cut | Bob"]
    table = "\n".join(indent + row for row in rows)
    elements = partition_md(text=intro + f"1) Schedule\n{table}\n2) Next", languages=[""])

    assert [(e.category, e.text) for e in elements[-3:]] == [
        ("ListItem", "Schedule"),
        ("Table", "Step Owner 1) Wash Ann 2) Cut Bob"),
        ("ListItem", "Next"),
    ]
    assert "<td>1) Wash</td><td>Ann</td>" in elements[-2].metadata.text_as_html


def test_partition_md_recognizes_several_lists_and_tables_after_text():
    text = (
        "Fruit:\n- apple\n- pear\n\n"
        "Prices:\n| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "Steps:\n1. Wash\n2. Eat"
    )

    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements] == [
        "Fruit:",
        "apple",
        "pear",
        "Prices:",
        "A B 1 2",
        "Steps:",
        "Wash",
        "Eat",
    ]
    assert [i for i, e in enumerate(elements) if e.category == "ListItem"] == [1, 2, 6, 7]
    assert [i for i, e in enumerate(elements) if e.category == "Table"] == [4]


@pytest.mark.parametrize(
    "text",
    [
        "The hotel was finished in\n2024. It has nine floors.",
        "The meeting is on the third floor\n*\nask at the desk.",
        "The meeting is on the third floor\n-not the fourth.",
        "It costs | a lot\nbut it is | worth it.",
        "It runs `a\n    - b` in a shell.",
        "The meeting is on the third floor\n- -\nask at the desk.",
        "The meeting is on the third floor\n*   *   *\nask at the desk.",
        # -- only the first two lines look like a list or a table --
        "Intro\n- item\n===",
        "Intro\n- item\n--",
        "Intro\n" + "| A |\n|---|\nplain\n" * 100,
    ],
    ids=[
        "number-not-1",
        "empty-item",
        "no-space",
        "pipes-without-a-table",
        "indented-line",
        "empty-item-in-an-item",
        "wide-thematic-break",
        "item-then-equals-signs",
        "item-then-dashes",
        "repeated-table-start",
    ],
)
def test_partition_md_keeps_a_wrapped_paragraph_together(text: str):
    elements = partition_md(text=text, languages=[""])

    assert len(elements) == 1
    assert elements[0].category not in ("ListItem", "Table")


def test_partition_md_does_not_look_for_lists_or_tables_in_code():
    text = (
        "Run this:\n```\nfiles\n- a\n- b\n```\n\n"
        "1. Then this:\n\n    ```\n    files\n    - a\n    ```"
    )

    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements if e.category == "CodeSnippet"] == ["files\n- a\n- b"]
    assert [e.text for e in elements if e.category == "ListItem"] == ["Then this:"]


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (
            "1. Apply this change:\n\n"
            "    ```diff\n    context\n\n    more context\n    - old line\n    + new line\n    ```",
            "more context\n- old line\n+ new line",
        ),
        (
            "> ```diff\n> context\n>\n> more context\n> - old line\n> + new line\n> ```",
            "more context\n- old line\n+ new line",
        ),
        ("> ~~~\n> a: 1\n>\n> steps:\n> 1. build\n> ~~~", "steps:\n1. build"),
        ("> ```\n> a\n>\n> SQL:\n> | A | B |\n> |---|---|\n> ```", "SQL:\n| A | B |\n|---|---|"),
        ('```js title="app.js"\n/*\n\nNotes\n- one\n*/\n```', "Notes\n- one\n*/"),
        (
            "> ````markdown\n> ```yaml\n> steps:\n> - name: build\n> ```\n> ````",
            "steps:\n- name: build",
        ),
        ("> ```\n> ~~~\n> a\n> - b\n> ```", "a\n- b"),
        (
            "- Config:\n\n    ```yaml\n    services:\n      - web\n      - db\n    ```",
            "- web\n- db",
        ),
        (
            "> - Config:\n>\n"
            ">     ```yaml\n>     services:\n>       - web\n>       - db\n>     ```",
            "- web\n- db",
        ),
        ("1. Config:\n\n    ```yaml\n    services:\n       - web\n    ```", "services:\n- web"),
    ],
    ids=[
        "in-a-list-item",
        "in-a-blockquote",
        "numbered-list",
        "table",
        "unknown-info-string",
        "fence-in-a-longer-fence",
        "other-fence-in-a-fence",
        "indented-in-a-list-item",
        "indented-in-a-list-item-in-a-blockquote",
        "indented-in-a-numbered-item",
    ],
)
def test_partition_md_does_not_look_for_lists_or_tables_in_a_fence_left_in_place(
    text: str, code: str
):
    """The `fenced_code` extension only takes out a fence that is not nested or unusual."""
    elements = partition_md(text=text, languages=[""])

    assert [
        e.text
        for e in elements
        if e.category in ("ListItem", "Table") and e.text not in ("Apply this change:", "Config:")
    ] == []
    assert " ".join(code.split()) in " ".join(e.text for e in elements)


@pytest.mark.parametrize("extension", ["tables", "codehilite"])
def test_partition_md_recognizes_a_list_after_a_fence_with_an_unknown_info_string(extension: str):
    """The `fenced_code` extension pairs the end of the first fence with the end of the second."""
    text = (
        '```py title="app.py"\nx = 1\n```\n\nInstall:\n\n```bash\npip install x\n```\n\n'
        "Fruit:\n- apple\n- pear\n\none\n* * *\ntwo"
    )

    elements = partition_md(text=text, extensions=["fenced_code", extension], languages=[""])

    assert [e.text for e in elements[-5:]] == ["Fruit:", "apple", "pear", "one", "two"]
    assert [e.text for e in elements if e.category == "ListItem"] == ["apple", "pear"]


@pytest.mark.parametrize("extension", ["tables", "codehilite"])
def test_partition_md_does_not_look_for_a_list_after_a_fence_with_a_longer_end(extension: str):
    """The `fenced_code` extension pairs the start of the first fence with the start of the next."""
    text = "```\ncode\n````\n\nThen:\n\n```\nfiles\n- a\n- b\n```"

    elements = partition_md(text=text, extensions=["fenced_code", extension], languages=[""])

    assert [e.category for e in elements if e.category == "ListItem"] == []
    assert "files - a - b" in elements[-1].text


@pytest.mark.parametrize(
    ("text", "extension"),
    [
        ("Text[^1].\n\n[^1]: ```yaml\n    services:\n    - web\n    ```", "footnotes"),
        ("Text[^1].\n\n[^1]: ```yaml\n    services:\n    - web\n\n    a: 1\n    ```", "footnotes"),
        ("Term\n:   ```yaml\n    services:\n    - web\n    ```", "def_list"),
        ("Term\n: ```yaml\n    services:\n    - web\n\n    a: 1\n    ```", "def_list"),
    ],
    ids=["footnote", "footnote-with-blank-line", "definition", "definition-with-blank-line"],
)
def test_partition_md_finds_a_fence_in_a_footnote_or_definition(text: str, extension: str):
    elements = partition_md(
        text=f"{text}\n\nFruit:\n- apple",
        extensions=["tables", "fenced_code", extension],
        languages=[""],
    )

    assert "services: - web" in " ".join(e.text for e in elements)
    assert "web" not in [e.text.rstrip(" `") for e in elements]
    assert "apple" in [e.text for e in elements if e.category == "ListItem"]


@pytest.mark.parametrize(
    "html",
    [
        "<!--\n```\n-->",
        "> <!--\n> ```\n> -->",
        "<!-- a -->",
        "<pre>\n\n```\n</pre>",
        "<pre>\n</style>\n```\n</pre>",
        "<script>\n```\n</script >",
        "<pre-commit>\n",
        "<script_name>\n",
        "<div>\n```\n</div>",
        "<details>\n<summary>More</summary>\n\nText\n\n</details>",
    ],
    ids=[
        "comment",
        "comment-in-a-blockquote",
        "one-line-comment",
        "pre",
        "other-end-tag-in-pre",
        "space-in-end-tag",
        "tag-that-starts-like-pre",
        "tag-that-starts-like-script",
        "div",
        "details",
    ],
)
def test_partition_md_does_not_look_for_a_fence_in_raw_html(html: str):
    elements = partition_md(text=f"{html}\n\n- - -\n\nFruit:\n- apple", languages=[""])

    assert [e.text for e in elements][-2:] == ["Fruit:", "apple"]
    assert [e.text for e in elements if e.category == "ListItem"] == ["apple"]


@pytest.mark.parametrize(
    "text",
    [
        "> ```\n> a\n> - - -\n> b\n> ```",
        "> ```\n> # Prices\n> | A | B |\n> |---|---|\n> | 1 | 2 |\n> ```",
        "> ```\n> > a\n> > - b\n> ```",
        "<!--\n```\n-->\n- - -\nText",
        "> <!--\n> Fruit:\n> - apple\n> -->",
        "```{.yaml} {.wide}\na:\n- b\n```",
        "Steps:\n1. Add this:\n   ```yaml\n   services:\n   - web\n   ```\n2. Run it",
        "* * *\n  ```js title='a.js'\n/*\n- b\n\n*/\n```",
        "```{.yaml} {.wide}\na: 1\n```\n\nThen:\n\n```\nfiles\n- a\n- b\n```",
        # -- a list with a line that is also in code or in raw HTML --
        "<!--\n- apple\n-->\n\nFruit:\n- apple\n- pear",
        "- Config:\n\n   ```yaml\n   parts:\n   - web\n   ```\n\nParts:\n- web\n- db",
        "```\n- pear\n```\n\nFruit:\n- apple\n- pear",
        "Steps:\n1. ```bash\n\n   pip install x\n   ```\n2. Run it",
        "- Linux\n\n    Steps:\n    1. Install:\n\n        ```\n        # install it\n        ```",
        # -- a line that would make an item a heading or a table --
        "Intro\n- a\n- b\n===",
        "Intro\n- a\n- b\n--",
        "Intro\n- a\n- b | c\n---|---",
        # -- an item that defines a link, which has no text of its own --
        "Links:\n- [x]: http://a.example\n- b\n\nSee [x].",
        "Links:\n- a\n- - [x]: http://a.example\n\nSee [x].",
        "Links:\n1. [x]: http://a.example\n2. b\n===\n\nSee [x].",
    ],
    ids=[
        "thematic-break",
        "table-after-a-heading",
        "blockquote",
        "fence-in-a-comment",
        "list-in-a-comment",
        "unknown-attributes",
        "list-with-a-list-in-its-code",
        "after-a-thematic-break",
        "unknown-attributes-then-a-fence",
        "item-also-in-a-comment",
        "item-also-in-a-fence-left-in-place",
        "item-also-in-a-fence",
        "start-of-a-fence-in-an-item",
        "code-after-a-list-in-a-list-item",
        "equals-signs-after-the-last-item",
        "dashes-after-the-last-item",
        "table-in-the-last-item",
        "link-definition",
        "link-definition-in-an-item-in-an-item",
        "link-definition-and-equals-signs",
    ],
)
def test_partition_md_leaves_code_and_the_lists_around_it_to_python_markdown(text: str):
    html = markdown.markdown(text, extensions=["tables", "fenced_code"])
    expected = partition_html(text=html, languages=[""])

    elements = partition_md(text=text, languages=[""])

    assert [(e.category, e.text) for e in elements] == [(e.category, e.text) for e in expected]


@pytest.mark.parametrize(
    "text",
    [
        "Steps:\n1. Install:\n\n    # install it\n    pip install x",
        "Steps:\n1. Install:\n\n    ```bash\n    # install it\n    pip install x\n    ```",
        "Steps:\n1. Install:\n\n\n\n    # install it\n    pip install x",
        "> Steps:\n> 1. Install:\n>\n>     # install it\n>     pip install x",
        "> Steps:\n> 1. Install:\n\n>     # install it\n>     pip install x",
        "Steps:\n- Install:\n\n[docs]: https://example.com\n\n    # install it\n    pip install x",
        "!!! note\n    Steps:\n    - Install:\n\n        # install it\n        pip install x",
        "!!! note\n\n    Steps:\n    - Install:\n\n    [d]: http://a.example\n\n        # install",
    ],
    ids=[
        "indented",
        "indented-fence",
        "more-blank-lines",
        "in-a-blockquote",
        "in-the-next-of-two-blockquotes",
        "after-a-link-definition",
        "in-an-admonition",
        "after-a-link-definition-in-an-admonition",
    ],
)
def test_partition_md_keeps_code_after_a_list_as_it_is(text: str):
    """Python-Markdown reads an indented block after a list as text in the last item."""
    extensions = ["tables", "fenced_code", "admonition"]
    html = markdown.markdown(text, extensions=extensions)
    code = partition_html(text=html, languages=[""])[-1]

    elements = partition_md(text=text, extensions=extensions, languages=[""])

    assert code.category == "CodeSnippet"
    assert [e.text for e in elements[-3:]] == ["Steps:", "Install:", code.text]
    assert [e.category for e in elements[-2:]] == ["ListItem", "CodeSnippet"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- a\n  - b\n    - c\n- d", [("a", 1), ("b", 2), ("c", 3), ("d", 1)]),
        ("- a\n    - b\n        - c", [("a", 1), ("b", 2), ("c", 3)]),
        ("1. a\n   - b\n   - c\n2. d", [("a", 1), ("b", 2), ("c", 2), ("d", 1)]),
        ("- a\n  1. b\n  2. c", [("a", 1), ("b", 2), ("c", 2)]),
        ("- a\n\n  - b\n\n  - c\n\n- d", [("a", 1), ("b", 2), ("c", 2), ("d", 1)]),
        ("- a\n  - b\n    goes on\n  - c", [("a", 1), ("b goes on", 2), ("c", 2)]),
        ("- a\n\n  text\n  - b\n- c", [("a", 1), ("text", None), ("b", 2), ("c", 1)]),
        ("text\n- a\n  - b", [("text", None), ("a", 1), ("b", 2)]),
        # -- one space is not enough, and a line that is not in a list item stays as it is --
        ("- a\n - b\n- c", [("a", 1), ("b", 1), ("c", 1)]),
        ("- a\n  * * *\n- b", [("a", 1), ("b", 1)]),
        (
            "It rained in\n2024. It was wet.\n  - b",
            [("It rained in 2024. It was wet.", None), ("b", 1)],
        ),
    ],
)
def test_partition_md_reads_a_list_in_a_list(text: str, expected: list[tuple[str, int | None]]):
    elements = partition_md(text=text, languages=[""])
    assert [(e.text, e.metadata.category_depth) for e in elements] == expected


def test_partition_md_makes_an_item_the_parent_of_the_list_in_it():
    fruit, apple, pear, bread = partition_md(text="- fruit\n  - apple\n  - pear\n- bread")

    assert apple.metadata.parent_id == pear.metadata.parent_id == fruit.id
    assert bread.metadata.parent_id == fruit.metadata.parent_id is None


@pytest.mark.parametrize(
    "text",
    [
        "- a\n\n      x = 1\n        y = 2",
        "- a\n  - b\n\n        x = 1\n          y = 2",
        "- a\n    - b\n\n            x = 1\n              y = 2",
    ],
)
def test_partition_md_keeps_indented_code_in_a_list_item(text: str):
    code = partition_md(text=text, languages=[""])[-1]
    assert (code.category, code.text) == ("CodeSnippet", "x = 1\n  y = 2")


def test_partition_md_recognizes_a_loose_list_right_after_a_line_of_text():
    text = "Fruit:\n- apple\n\n- pear\n\n    It is green.\n\nThis is text after the list."

    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements] == [
        "Fruit:",
        "apple",
        "pear",
        "It is green.",
        "This is text after the list.",
    ]
    assert [e.text for e in elements if e.category == "ListItem"] == ["apple", "pear"]


@pytest.mark.parametrize(
    "text",
    [
        "```sql\nSELECT\n * FROM users\n```",
        "Text\n\n    :::sql\n    ```\n    SELECT\n    * FROM users\n    ```",
    ],
    ids=["fence", "fence-in-an-indented-block"],
)
def test_partition_md_keeps_highlighted_code_as_it_is(text: str):
    elements = partition_md(text=text, extensions=["fenced_code", "codehilite"], languages=[""])

    assert elements[-1].category == "CodeSnippet"
    assert "* FROM users" in elements[-1].text
    assert "\x02" not in elements[-1].text


@pytest.mark.parametrize(
    "text",
    [
        "> ```\n> a\n>\n> b\n> ```\n>\n> Fruit:\n> - apple",
        "> ```\n> a\n> `````\n>\n> Fruit:\n> - apple",
        "> ```\n> a\n\nFruit:\n- apple",
        "1. Step\n\n    ```\n    a\n\nFruit:\n- apple",
        '```js title="app.js"\na\n```\n\nFruit:\n- apple',
        '```js title="app.js"\na\n```\nFruit:\n- apple',
    ],
    ids=[
        "closed",
        "closed-by-a-longer-fence",
        "blockquote-ends",
        "list-item-ends",
        "top-level",
        "no-blank-line",
    ],
)
def test_partition_md_recognizes_a_list_after_text_again_when_a_fence_ends(text: str):
    elements = partition_md(text=text, languages=[""])

    assert [e.text for e in elements if e.category == "ListItem"][-1:] == ["apple"]


@pytest.mark.parametrize("extension", ["extra", "md_in_html", "sane_lists"])
def test_partition_md_recognizes_a_list_after_text_with_other_extensions(extension: str):
    elements = partition_md(text="Fruit:\n- apple", extensions=[extension], languages=[""])

    assert [e.text for e in elements] == ["Fruit:", "apple"]
    assert elements[1].category == "ListItem"


def test_partition_md_reads_a_definition_after_a_list_that_follows_text():
    text = "Fruit:\n- apple\n\n:   A sweet one."

    elements = partition_md(text=text, extensions=["def_list"], languages=[""])

    assert [e.text for e in elements] == ["Fruit:", "apple", "A sweet one."]


def test_partition_md_keeps_the_paragraph_when_a_list_processor_of_the_caller_refuses_the_list():
    class NoList(UListProcessor):
        def run(self, parent: Any, blocks: list[str]) -> bool:
            return False

    class NoListExtension(Extension):
        def extendMarkdown(self, md: markdown.Markdown) -> None:
            md.parser.blockprocessors.register(NoList(md.parser), "ulist", 30)

    elements = partition_md(
        text="Fruit:\n- apple", extensions=["tables", NoListExtension()], languages=[""]
    )

    assert [e.text for e in elements] == ["Fruit: - apple"]


def test_partition_md_finds_a_table_after_text_only_when_the_extension_is_on():
    text = "Prices:\n| A | B |\n|---|---|\n| 1 | 2 |\n\nFruit:\n- apple"

    elements = partition_md(text=text, extensions=["fenced_code"], languages=[""])

    assert [e.category for e in elements if e.category in ("ListItem", "Table")] == ["ListItem"]


def test_partition_md_links_continuation_paragraphs_of_a_loose_list_to_their_list_item():
    text = "- First item.\n\n    Continuation.\n\n- Second item.\n\nText after the list.\n"

    first, continuation, second, after_list = partition_md(text=text, languages=[""])

    assert (first.category, first.text) == ("ListItem", "First item.")
    assert continuation.text == "Continuation."
    assert continuation.category != "ListItem"
    assert continuation.metadata.parent_id == first.id
    assert (second.category, second.text) == ("ListItem", "Second item.")
    assert second.metadata.parent_id is None
    assert after_list.text == "Text after the list."
    assert after_list.metadata.parent_id is None


def test_partition_md_from_filename():
    filename = example_doc_path("README.md")
    elements = partition_md(filename=filename)

    assert len(elements) > 0
    assert "PageBreak" not in [elem.category for elem in elements]
    assert isinstance(elements[0], Title)
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"md"}


def test_partition_md_from_file():
    filename = example_doc_path("README.md")
    with open(filename, "rb") as f:
        elements = partition_md(file=f)
    assert len(elements) > 0


def test_partition_md_from_text():
    with open(example_doc_path("README.md")) as f:
        text = f.read()

    elements = partition_md(text=text)

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


def test_partition_md_from_text_works_with_empty_string():
    assert partition_md(text="") == []


def test_partition_md_from_text_works_with_a_document_of_only_a_comment():
    assert partition_md(text="<!-- TODO -->\n") == []


def test_partition_md_with_whitespace_text_still_validates_extensions():
    with pytest.raises(ValueError, match="Each entry in 'extensions'"):
        partition_md(text=" \n\t", extensions=[42])


class MockResponse:
    def __init__(self, text: str, status_code: int, headers: dict[str, Any] = {}):
        self.text = text
        self.content = text.encode("utf-8")
        self.status_code = status_code
        self.ok = status_code < 300
        self.headers = headers


def test_partition_md_from_url():
    filename = example_doc_path("README.md")
    with open(filename) as f:
        text = f.read()

    response = MockResponse(
        text=text,
        status_code=200,
        headers={"Content-Type": "text/markdown"},
    )
    with patch("unstructured.partition.md.safe_get", return_value=response) as _:
        elements = partition_md(url="https://fake.url")

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


def test_partition_md_from_url_uses_headers_and_ssl_verify():
    response = MockResponse(
        text="# Title", status_code=200, headers={"Content-Type": "text/markdown"}
    )
    headers = {"Authorization": "Bearer token"}
    with patch("unstructured.partition.md.safe_get", return_value=response) as safe_get_:
        elements = partition_md(url="https://fake.url", headers=headers, ssl_verify=False)

    safe_get_.assert_called_once_with("https://fake.url", headers=headers, verify=False)
    assert [e.text for e in elements] == ["Title"]


def test_partition_md_from_url_verifies_ssl_by_default():
    response = MockResponse(
        text="# Title", status_code=200, headers={"Content-Type": "text/markdown"}
    )
    with patch("unstructured.partition.md.safe_get", return_value=response) as safe_get_:
        partition_md(url="https://fake.url")

    safe_get_.assert_called_once_with("https://fake.url", headers={}, verify=True)


def test_partition_md_from_url_reads_a_UTF_8_document_that_declares_no_charset():
    # -- `requests` decodes a `text/*` response without a charset as ISO-8859-1 --
    text = "It’s a naïve “quote” — 中文 … résumé"
    response = http_response(f"# Café menü\n\n{text}\n".encode("utf-8"), "text/markdown")

    with patch("unstructured.partition.md.safe_get", return_value=response):
        elements = partition_md(url="https://example.com/menu.md")

    assert [e.text for e in elements] == ["Café menü", text]


def test_partition_md_from_url_ignores_an_encoding_named_in_an_HTML_example():
    text = "Le café est fermé."
    document = f'{text}\n\n```html\n<meta charset="windows-1251">\n```\n'.encode("latin-1")

    with patch(
        "unstructured.partition.md.safe_get",
        return_value=http_response(document, "text/markdown"),
    ):
        elements = partition_md(url="https://example.com/page.md")

    assert elements[0].text == text


def test_partition_md_from_url_raises_with_bad_status_code():
    filename = example_doc_path("README.md")
    with open(filename) as f:
        text = f.read()

    response = MockResponse(
        text=text,
        status_code=500,
        headers={"Content-Type": "text/html"},
    )
    with (
        patch("unstructured.partition.md.safe_get", return_value=response) as _,
        pytest.raises(ValueError),
    ):
        partition_md(url="https://fake.url")


def test_partition_md_from_url_raises_with_bad_content_type():
    filename = example_doc_path("README.md")
    with open(filename) as f:
        text = f.read()

    response = MockResponse(
        text=text,
        status_code=200,
        headers={"Content-Type": "application/json"},
    )
    with (
        patch("unstructured.partition.md.safe_get", return_value=response) as _,
        pytest.raises(ValueError),
    ):
        partition_md(url="https://fake.url")


def test_partition_md_raises_with_none_specified():
    with pytest.raises(ValueError):
        partition_md()


def test_partition_md_raises_with_too_many_specified():
    filename = example_doc_path("README.md")
    with open(filename) as f:
        text = f.read()

    with pytest.raises(ValueError):
        partition_md(filename=filename, text=text)


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_md_from_filename_gets_filename_from_filename_arg():
    elements = partition_md(example_doc_path("README.md"))

    assert len(elements) > 0
    assert all(e.metadata.filename == "README.md" for e in elements)


def test_partition_md_from_file_gets_filename_None():
    with open(example_doc_path("README.md"), "rb") as f:
        elements = partition_md(file=f)

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


def test_partition_md_from_filename_prefers_metadata_filename():
    elements = partition_md(example_doc_path("README.md"), metadata_filename="orig-name.md")

    assert len(elements) > 0
    assert all(element.metadata.filename == "orig-name.md" for element in elements)


def test_partition_md_from_file_prefers_metadata_filename():
    with open(example_doc_path("README.md"), "rb") as f:
        elements = partition_md(file=f, metadata_filename="orig-name.md")

    assert all(e.metadata.filename == "orig-name.md" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_md_gets_the_MD_MIME_type_in_metadata_filetype():
    MD_MIME_TYPE = "text/markdown"
    elements = partition_md(example_doc_path("README.md"))
    assert all(e.metadata.filetype == MD_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{MD_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_md_from_file_path_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.md.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_md(example_doc_path("README.md"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_md_from_file_gets_last_modified_None():
    with open(example_doc_path("README.md"), "rb") as f:
        elements = partition_md(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_md_from_text_gets_last_modified_None():
    with open(example_doc_path("README.md")) as f:
        text = f.read()

    elements = partition_md(text=text)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_md_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.md.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_md(
        example_doc_path("README.md"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_md_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("README.md"), "rb") as f:
        elements = partition_md(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_md_from_text_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("README.md")) as f:
        text = f.read()

    elements = partition_md(text=text, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_partition_md_with_json():
    with open(example_doc_path("README.md")) as f:
        text = f.read()
    elements = partition_md(text=text)
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_by_title_on_partition_md():
    filename = example_doc_path("README.md")
    elements = partition_md(filename)
    chunk_elements = partition_md(filename, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_md_element_metadata_has_languages():
    filename = "example-docs/README.md"
    elements = partition_md(filename=filename)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_md_respects_detect_language_per_element():
    filename = "example-docs/language-docs/eng_spa_mult.md"
    elements = partition_md(filename=filename, detect_language_per_element=True)
    langs = [element.metadata.languages for element in elements]
    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]


def test_partition_md_languages_empty_disables_detection():
    """Passing languages=[\"\"] disables language detection (no metadata.languages set)."""
    filename = "example-docs/README.md"
    elements = partition_md(filename=filename, languages=[""])
    # When detection is disabled, metadata.languages should not be set (None)
    for el in elements:
        assert el.metadata.languages is None


def test_partition_md_parse_table():
    filename = example_doc_path("simple-table.md")
    elements = partition_md(filename=filename)
    assert len(elements) > 0
    assert elements[0].category == ElementType.TABLE


@pytest.mark.parametrize("filename", ["umlauts-utf8.md", "umlauts-non-utf8.md"])
def test_partition_md_with_umlauts(filename: str):
    filename = example_doc_path(filename)
    elements = partition_md(filename=filename)
    assert len(elements) > 0
    assert elements[-1].text.endswith("äöüß")


def test_partition_md_xml_processing_instruction():
    xml_content = """```
<?xml version="1.0"?>
<sparql xmlns="http://www.w3.org/2005/sparql-results#">
  <head></head>
  <boolean>true</boolean>
</sparql>
```"""

    elements = partition_md(text=xml_content)
    assert len(elements) == 1


def test_partition_md_xml_processing_instruction_with_indents():
    xml_content = """```
  <?xml version="1.0"?>
<sparql xmlns="http://www.w3.org/2005/sparql-results#">
  <head></head>
  <boolean>true</boolean>
</sparql>
```"""

    elements = partition_md(text=xml_content)
    assert len(elements) == 1


def test_partition_md_non_xml_processing_instruction():
    php_content = """```
    <?php echo "hello"; ?>
    ```"""

    elements = partition_md(text=php_content)
    assert len(elements) == 1


def test_partition_fenced_code():
    filename = example_doc_path("codeblock.md")
    elements = partition_md(filename=filename)

    # Should have 5 elements: 2 titles and 3 code blocks
    assert len(elements) == 5

    assert elements[0].text == "HTML Example"

    expected_html = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Sample HTML</title>
</head>
<body>
    <h1>Hello, World!</h1>
    <p>This is a simple HTML example.</p>
</body>
</html>"""
    assert elements[1].text == expected_html

    assert elements[2].text == "XML Example"

    expected_xml = """<note>
    <to>Tove</to>
    <from>Jani</from>
    <heading>Reminder</heading>
    <body>Don't forget me this weekend!</body>
</note>"""
    assert elements[3].text == expected_xml

    assert elements[4].text == expected_xml


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The price is ~~20~~ 15 euros.", "The price is 20 15 euros."),
        ("~~Buy milk~~", "Buy milk"),
        ("~~See the **old** plan~~", "See the old plan"),
        ("See the **~~old~~ new** plan", "See the old new plan"),
        ("~~two\nlines~~", "two lines"),
        ("- ~~Buy milk~~", "Buy milk"),
        # -- these are not struck through on GitHub either --
        ("from ~~ 5 to ~~ 6 euros", "from ~~ 5 to ~~ 6 euros"),
        ("about ~~5 euros", "about ~~5 euros"),
        ("a ~~~b~~~ c", "a ~~~b~~~ c"),
        ("Write `~~old~~` for that.", "Write ~~old~~ for that."),
    ],
)
def test_partition_md_reads_strikethrough(text: str, expected: str):
    (element,) = partition_md(text=text)
    assert element.text == expected


def test_partition_md_reads_strikethrough_in_a_table_cell():
    (table,) = partition_md(text="| Item | Price |\n|---|---|\n| Desk | ~~20~~ 15 |\n")
    assert table.text == "Item Price Desk 20 15"


def test_partition_md_can_skip_strikethrough():
    (element,) = partition_md(text="The price is ~~20~~ 15 euros.", skip_strikethrough=True)
    assert element.text == "The price is 15 euros."


def test_partition_md_custom_extensions_parameter():
    """User can override markdown extensions via `extensions` kwarg (fixes #4006)."""
    text = """```bash
# create the container
docker run -dt --name unstructured downloads.unstructured.io/unstructured-io/unstructured:latest
```"""

    expected_body = (
        "# create the container\n"
        "docker run -dt --name unstructured "
        "downloads.unstructured.io/unstructured-io/unstructured:latest"
    )

    # Without fenced_code, ``#`` inside the fence is parsed as a heading (undesired).
    elements_tables_only = partition_md(text=text, extensions=["tables"])
    assert any(isinstance(el, Title) for el in elements_tables_only)

    # Default and explicit fenced_code keep the block as one element (CodeSnippet from HTML).
    assert len(partition_md(text=text)) == 1
    elements_fenced = partition_md(text=text, extensions=["fenced_code"])
    assert len(elements_fenced) == 1
    assert elements_fenced[0].category == ElementType.CODE_SNIPPET
    assert elements_fenced[0].text == expected_body

    # Extension instances (normal Python-Markdown API) match string extension names.
    elements_instance = partition_md(text=text, extensions=[FencedCodeExtension()])
    assert elements_instance == elements_fenced


def test_partition_md_extensions_not_list_raises():
    with pytest.raises(ValueError, match="'extensions' must be a list"):
        partition_md(text="# Hi", extensions=("tables",))  # type: ignore[arg-type]


def test_partition_md_extensions_invalid_item_raises():
    with pytest.raises(ValueError, match="Each entry in 'extensions'.*got int: 42"):
        partition_md(text="# Hi", extensions=["tables", 42])  # type: ignore[list-item]


def test_partition_md_tables_only_differs_from_default_for_code_fence():
    """Without ``fenced_code``, ``#`` inside a fence can become a Title (see #4006)."""
    text = """```bash
# line
```"""
    default_el = partition_md(text=text)[0]
    tables_only_els = partition_md(text=text, extensions=["tables"])
    assert default_el.category == ElementType.CODE_SNIPPET
    assert any(e.category == ElementType.TITLE for e in tables_only_els)


# -- footnotes -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "note",
    [
        "Unaudited",
        "Excludes the sale of the Pune office.",
    ],
)
def test_partition_md_keeps_a_footnote_and_its_marker(note: str):
    """A footnote of one word or URL was read as a link definition, so its text was lost."""
    elements = partition_md(text=f"Revenue grew 12%[^1] this year.\n\n[^1]: {note}\n")

    assert [e.text for e in elements] == ["Revenue grew 12%[^1] this year.", f"[^1]: {note}"]
    assert all(e.metadata.link_urls is None for e in elements)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/annual-report.pdf",
        "https://example.com/pkg/__init__.py",
        "https://example.com/_static_/report.pdf",
        "https://example.com/search?q=a*b*c&page=2",
    ],
)
def test_partition_md_keeps_the_url_of_a_footnote_exactly_and_as_a_link(url: str):
    elements = partition_md(text=f"Revenue grew 12%[^1] this year.\n\n[^1]: {url}\n")

    assert [e.text for e in elements] == ["Revenue grew 12%[^1] this year.", f"[^1]: {url}"]
    assert elements[0].metadata.link_urls is None
    assert elements[1].metadata.link_urls == [url]


@pytest.mark.parametrize("title", ["(accessed 2024)", '"Annual report"', "'Annual report'"])
def test_partition_md_keeps_the_url_of_a_footnote_followed_by_a_title(title: str):
    url = "https://example.com/pkg/__init__.py"

    elements = partition_md(text=f"See the code[^1].\n\n[^1]: {url} {title}\n")

    assert [e.text for e in elements] == ["See the code[^1].", f"[^1]: {url} {title}"]
    assert elements[1].metadata.link_urls == [url]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # -- Python-Markdown leaves the backslash before a quote in the text --
        (r'"The \"init\" module"', r'"The \"init\" module"'),
        (r"'It\'s the module'", r"'It\'s the module'"),
        (r"(see init\(\))", "(see init())"),
    ],
)
def test_partition_md_keeps_the_url_of_a_footnote_with_escapes_in_its_title(
    title: str, expected: str
):
    url = "https://example.com/pkg/__init__.py"

    elements = partition_md(text=f"See the code[^1].\n\n[^1]: {url} {title}\n")

    assert elements[1].text == f"[^1]: {url} {expected}"
    assert elements[1].metadata.link_urls == [url]


def test_partition_md_does_not_change_a_url_footnote_in_a_code_block():
    text = "Write it like this:\n\n    [^1]: https://example.com/a\n"

    assert partition_md(text=text)[-1].text == "[^1]: https://example.com/a"


def test_partition_md_reads_footnotes_without_a_blank_line_between_them_as_one_element():
    text = "Up[^1] and down[^2].\n\n[^1]: Unaudited\n[^2]: https://example.com/__q3__\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "Up[^1] and down[^2].",
        "[^1]: Unaudited [^2]: https://example.com/__q3__",
    ]
    assert elements[1].metadata.link_urls == ["https://example.com/__q3__"]


def test_partition_md_still_resolves_a_link_definition_next_to_a_footnote():
    text = "See [the report][q3] and the note[^src].\n\n[^src]: Unaudited\n[q3]: https://example.com/q3\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "See the report and the note[^src].",
        "[^src]: Unaudited",
    ]
    assert elements[0].metadata.link_urls == ["https://example.com/q3"]


def test_partition_md_does_not_use_a_footnote_as_a_link_definition():
    """A label that starts with "^" is a footnote, so `[report][^src]` is not a link to it."""
    text = "See [report][^src].\n\n[^src]: https://example.com/report\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "See [report][^src].",
        "[^src]: https://example.com/report",
    ]
    assert elements[0].metadata.link_urls is None
    assert elements[1].metadata.link_urls == ["https://example.com/report"]


@pytest.mark.parametrize("note", ["Unaudited", "https://example.com/__q3__", "Unaudited figures"])
def test_partition_md_keeps_a_table_that_a_footnote_follows_directly(note: str):
    text = f"Table 1: revenue\n| Region | Rev |\n|---|---|\n| EU | 5 |\n[^1]: {note}\n"

    elements = partition_md(text=text)

    assert elements[0].text == "Table 1: revenue"
    assert elements[1].category == ElementType.TABLE
    assert elements[1].text == f"Region Rev EU 5 [^1]: {note}"
    assert "<td>EU</td>" in elements[1].metadata.text_as_html


@pytest.mark.parametrize("note", ["Unaudited", "https://example.com/__q3__", "Unaudited figures"])
def test_partition_md_keeps_a_list_that_a_footnote_follows_directly(note: str):
    elements = partition_md(text=f"Drivers:\n- price\n- volume\n[^1]: {note}\n")

    assert [e.text for e in elements] == ["Drivers:", "price", f"volume [^1]: {note}"]
    assert [e.category for e in elements[1:]] == [ElementType.LIST_ITEM] * 2


@pytest.mark.parametrize("note", ["Unaudited", "https://example.com/__q3__"])
def test_partition_md_ends_a_table_at_a_short_footnote(note: str):
    table = "| Region | Rev |\n|---|---|\n| EU | 5 |\n"
    text = f"Table 1\n{table}[^1]: {note}\nTable 2\n{table}[^2]: {note}\nSales grew in Europe.\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "Table 1",
        f"Region Rev EU 5 [^1]: {note}",
        "Table 2",
        f"Region Rev EU 5 [^2]: {note}",
        "Sales grew in Europe.",
    ]
    assert [e.category == ElementType.TABLE for e in elements] == [False, True, False, True, False]


def test_partition_md_ends_a_list_at_a_short_footnote():
    text = "Steps:\n1. price\n2. volume\n[^1]: Unaudited\nNext:\n1. expansion\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "Steps:",
        "price",
        "volume [^1]: Unaudited",
        "Next:",
        "expansion",
    ]


def test_partition_md_ends_a_table_at_a_short_footnote_before_a_longer_one():
    table = "| Region | Rev |\n|---|---|\n| EU | 5 |\n"
    notes = "[^1]: Unaudited\n[^2]: Estimate\n[^3]: Excludes the Pune office.\n"

    with_sentence = partition_md(text=f"Table 1\n{table}{notes}Sales grew in Europe.\n")
    with_table = partition_md(text=f"Table 1\n{table}{notes}Table 2\n{table}")

    assert [e.text for e in with_sentence] == [
        "Table 1",
        "Region Rev EU 5 [^1]: Unaudited [^2]: Estimate",
        "[^3]: Excludes the Pune office. Sales grew in Europe.",
    ]
    assert [e.text for e in with_table] == [
        "Table 1",
        "Region Rev EU 5 [^1]: Unaudited [^2]: Estimate",
        "[^3]: Excludes the Pune office. Table 2",
        "Region Rev EU 5",
    ]


def test_partition_md_ends_a_list_at_a_short_footnote_before_a_longer_one():
    text = (
        "Steps:\n1. price\n2. volume\n"
        "[^1]: Unaudited\n[^2]: Excludes the Pune office.\nNext:\n1. expansion\n"
    )

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        "Steps:",
        "price",
        "volume [^1]: Unaudited",
        "[^2]: Excludes the Pune office. Next:",
        "expansion",
    ]


def test_partition_md_footnotes_extension_still_applies_when_requested():
    text = "Revenue grew[^1].\n\n[^1]: Unaudited\n"

    elements = partition_md(text=text, extensions=["footnotes"])

    assert elements[0].metadata.link_urls == ["#fn:1"]
    assert elements[1].category == ElementType.LIST_ITEM
    assert elements[1].text.startswith("Unaudited")


def test_partition_md_keeps_a_reference_processor_from_a_caller_supplied_extension():
    class NoReferences(BlockProcessor):
        def test(self, parent: Any, block: str) -> bool:
            return False

    class NoReferencesExtension(Extension):
        def extendMarkdown(self, md: Markdown) -> None:
            md.parser.blockprocessors.register(NoReferences(md.parser), "reference", 15)

    elements = partition_md(text="[q3]: Unaudited\n", extensions=[NoReferencesExtension()])

    assert [e.text for e in elements] == ["[q3]: Unaudited"]


def test_partition_md_keeps_a_configured_reference_processor_from_a_caller_supplied_extension():
    class BraceReferencesExtension(Extension):
        """Reads link definitions like `{id}: url`, at a priority of its own."""

        def extendMarkdown(self, md: Markdown) -> None:
            processor = ReferenceProcessor(md.parser)
            processor.RE = re.compile(r"^{([^{}]*)}:[ ]*([^\s]+)()()()()$", re.MULTILINE)
            md.parser.blockprocessors.register(processor, "reference", 18)

    text = "See [the report][q3].\n\n{q3}: https://example.com/q3\n"

    elements = partition_md(text=text, extensions=[BraceReferencesExtension()])

    assert [e.text for e in elements] == ["See the report."]
    assert elements[0].metadata.link_urls == ["https://example.com/q3"]


# -- encoding -------------------------------------------------------------------------------------

# cp1252 is the discriminator here: charset detection misreads these bytes, so an explicit
# `encoding` is the only way to recover the text. A UTF-16 payload carries a BOM and decodes
# correctly either way, so it would pass even if the argument were ignored.
_CP1252_TEXT = "Café naïve sección"
_CP1252_DOC = f"# Heading\n\n{_CP1252_TEXT}\n"


def test_partition_md_honors_an_explicit_encoding_for_a_filename(tmp_path: pathlib.Path):
    path = tmp_path / "cp1252.md"
    path.write_bytes(_CP1252_DOC.encode("cp1252"))

    elements = partition_md(filename=str(path), encoding="cp1252")

    assert _CP1252_TEXT in " ".join(e.text for e in elements)


def test_partition_md_honors_an_explicit_encoding_for_a_file_like_object():
    elements = partition_md(file=io.BytesIO(_CP1252_DOC.encode("cp1252")), encoding="cp1252")

    assert _CP1252_TEXT in " ".join(e.text for e in elements)


def test_partition_md_still_detects_the_encoding_when_none_is_given(tmp_path: pathlib.Path):
    # Omitting `encoding` must keep the previous auto-detecting behavior.
    path = tmp_path / "utf8.md"
    path.write_bytes(_CP1252_DOC.encode("utf-8"))

    elements = partition_md(filename=str(path))

    assert _CP1252_TEXT in " ".join(e.text for e in elements)


@pytest.mark.parametrize("from_file", [False, True])
def test_partition_md_drops_a_utf8_bom_when_utf8_is_given_explicitly(
    tmp_path: pathlib.Path, from_file: bool
):
    # Windows editors often save Markdown with a UTF-8 BOM. Left in place, it sits before the
    # first `#` and the heading is read as plain text.
    path = tmp_path / "bom.md"
    path.write_bytes(b"\xef\xbb\xbf# Quarterly Report\n\nRevenue grew by twelve percent.\n")

    if from_file:
        with open(path, "rb") as f:
            elements = partition_md(file=f, encoding="utf-8")
    else:
        elements = partition_md(filename=str(path), encoding="utf-8")

    assert elements[0] == Title("Quarterly Report")


def test_partition_md_keeps_words_and_numbers_whole_in_table_cells():
    text = "| Item | Price |\n|---|---|\n| [Desk](u), oak | **20**,00 |\n"

    (table,) = partition_md(text=text)

    assert table.text == "Item Price Desk, oak 20,00"
    assert table.metadata.text_as_html is not None
    assert "<td>Desk, oak</td><td>20,00</td>" in table.metadata.text_as_html


@pytest.mark.parametrize("skip", [False, True])
@pytest.mark.parametrize(
    "text", ["Sizes (~~5) vs (~~6) kg", "Allow ~~5-~~10 minutes.", r"~~old\~~"]
)
def test_strikethrough_keeps_literal_markers(text: str, skip: bool):
    (element,) = partition_md(text=text, languages=[""], skip_strikethrough=skip)
    assert element.text == text


@pytest.mark.parametrize("skip", [False, True])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Approx ~~5 kg  \n~~ 6 kg", "Approx ~~5 kg ~~ 6 kg"),
        ("~~  \nold~~ new", "~~ old~~ new"),
        ("See https://example.com/~~tmp~~/x now", "See https://example.com/~~tmp~~/x now"),
        ("www.example.org/~~tmp~~/x", "www.example.org/~~tmp~~/x"),
    ],
)
def test_strikethrough_preserves_urls_and_hard_breaks(text: str, expected: str, skip: bool):
    (element,) = partition_md(text=text, languages=[""], skip_strikethrough=skip)
    assert element.text == expected


@pytest.mark.parametrize("skip", [False, True])
def test_strikethrough_can_contain_a_hard_break_after_a_url(skip: bool):
    text = "https://example.com/~~tmp~~/x ~~two  \nlines~~ end"
    (element,) = partition_md(text=text, languages=[""], skip_strikethrough=skip)
    expected = "end" if skip else "two lines end"
    assert element.text == f"https://example.com/~~tmp~~/x {expected}"


@pytest.mark.parametrize("indent", ["", "  "])
def test_nested_indent_keeps_wrapped_years(indent: str):
    text = f"- a\n\n  We met in\n{indent}2024. It was wet."
    elements = partition_md(text=text, languages=[""])
    assert [e.text for e in elements] == ["a", "We met in 2024. It was wet."]


@pytest.mark.parametrize("boundary", ["### Added", "***", "> q"])
def test_nested_indent_ends_at_an_outer_block(boundary: str):
    text = f"- Fixed a crash.\n{boundary}\n  - A new flag.\n  - A new option."
    elements = partition_md(text=text, languages=[""])
    assert [(e.text, e.metadata.category_depth) for e in elements if e.category == "ListItem"] == [
        ("Fixed a crash.", 1),
        ("A new flag.", 1),
        ("A new option.", 1),
    ]


@pytest.mark.parametrize("heading", ["#5154", "#Added", "===", "--"])
def test_nested_indent_ends_at_a_hash_or_setext_heading(heading: str):
    text = f"- Fixed the crash reported in\n{heading}\n  - also covers tables\n  - and code"
    elements = partition_md(text=text, languages=[""])
    assert [(e.text, e.metadata.category_depth) for e in elements[-2:]] == [
        ("also covers tables", 1),
        ("and code", 1),
    ]
    assert all(e.category == "ListItem" for e in elements[-2:])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. a\n\n   We met in\n2024. It was wet.", ["a", "We met in 2024. It was wet."]),
        (
            "- a\n  1. b\n\n     We met in\n  2024. It was wet.",
            ["a", "b", "We met in 2024. It was wet."],
        ),
    ],
)
def test_nested_indent_keeps_wrapped_years_after_ordered_items(text: str, expected: list[str]):
    elements = partition_md(text=text, languages=[""])
    assert [e.text for e in elements] == expected


def test_nested_indent_does_not_turn_a_paragraph_after_a_heading_into_code():
    elements = partition_md(text="- a\n## Head\n\n  Some intro text.", languages=[""])
    assert elements[-1].category != "CodeSnippet"
    assert elements[-1].text == "Some intro text."


def test_nested_indent_distinguishes_a_list_from_the_same_line_in_code():
    elements = partition_md(text="~~~\n- b\n~~~\n\n- x\n  - y\n  - b\n  - z", languages=[""])
    assert [(e.text, e.metadata.category_depth) for e in elements if e.category == "ListItem"] == [
        ("x", 1),
        ("y", 2),
        ("b", 2),
        ("z", 2),
    ]


@pytest.mark.parametrize(
    ("text", "depths", "expected"),
    [
        ("- a\n  1. b\n  2. c", [1, 2, 2], ["a", "b", "c"]),
        ("1. a\n\n   text\n2. b", [1, 1], ["a", "text", "b"]),
        ("- a\nlazy\n  - b", [1, 2], ["a lazy", "b"]),
        ("8. a\n\n   text\n9. b", [1, 1], ["a", "text", "b"]),
        ("1. a\n\n   text\n1. b", [1, 1], ["a", "text", "b"]),
        ("- a\n  1. b\n\n     text\n  2. c", [1, 2, 2], ["a", "b", "text", "c"]),
        ("1. a\n8. b", [1, 1], ["a", "b"]),
    ],
)
def test_nested_indent_preserves_list_continuations(
    text: str, depths: list[int], expected: list[str]
):
    elements = partition_md(text=text, languages=[""])
    assert [e.metadata.category_depth for e in elements if e.category == "ListItem"] == depths
    assert [e.text for e in elements] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "- Fixed the parser\n\n  Thanks to everyone who reported it, see\n"
            "  #5154 for the discussion.",
            [
                "Fixed the parser",
                "Thanks to everyone who reported it, see #5154 for the discussion.",
            ],
        ),
        ("- a\n\n  #5154 is fixed now.", ["a", "#5154 is fixed now."]),
        ("- a\n\n  Run `code\n  #5154 now` please.", ["a", "Run code #5154 now please."]),
    ],
)
def test_nested_indent_preserves_literal_hashes(text: str, expected: list[str]):
    elements = partition_md(text=text, languages=[""])
    assert [e.text for e in elements] == expected
    assert elements[0].category == "ListItem"
    assert elements[1].category == "NarrativeText"


def test_nested_indent_preserves_actual_heading():
    elements = partition_md(text="- a\n\n  ## Head", languages=[""])
    assert [(e.category, e.text) for e in elements] == [("ListItem", "a"), ("Title", "Head")]


@pytest.mark.parametrize("marker", ["-", "1."])
@pytest.mark.parametrize("rule", ["***", "---", "___"])
@pytest.mark.parametrize(
    ("following", "category", "content", "depth"),
    [
        ("- b", "ListItem", "b", 2),
        ("1. b", "ListItem", "b", 2),
        ("more about a", "UncategorizedText", "more about a", None),
        ("\nmore about a", "UncategorizedText", "more about a", None),
    ],
)
def test_nested_indent_keeps_content_after_a_rule(
    marker: str, rule: str, following: str, category: str, content: str, depth: int | None
):
    indent = " " * (len(marker) + 1)
    body = following.replace("\n", "\n" + indent)
    text = f"{marker} a\n{indent}{rule}\n{indent}{body}"
    parent, child = partition_md(text=text, languages=[""])

    assert (parent.category, parent.text, parent.metadata.category_depth) == ("ListItem", "a", 1)
    assert (child.category, child.text, child.metadata.category_depth) == (category, content, depth)
    assert child.metadata.parent_id == parent.id


def test_nested_indent_ends_a_rule_before_an_outer_item():
    elements = partition_md(text="- a\n  ***\n- b", languages=[""])
    assert [(e.category, e.text, e.metadata.category_depth) for e in elements] == [
        ("ListItem", "a", 1),
        ("ListItem", "b", 1),
    ]


def test_nested_indent_rule_between_items():
    elements = partition_md(text="- a\n  - b\n  ---\n  - c", languages=[""])
    assert [(e.category, e.text) for e in elements] == [
        ("ListItem", "a"),
        ("ListItem", "b"),
        ("ListItem", "c"),
    ]
    a, b, c = elements
    assert [e.metadata.category_depth for e in elements] == [1, 2, 2]
    assert b.metadata.parent_id == c.metadata.parent_id == a.id


def test_nested_indent_keeps_setext_heading():
    elements = partition_md(text="- a\n\n  Heading\n  ---", languages=[""])
    assert [(e.category, e.text) for e in elements] == [("ListItem", "a"), ("Title", "Heading")]


@pytest.mark.parametrize("body", ["- b", "- b\n- c", "- c\n- b"])
def test_nested_indent_does_not_shift_paragraph_after_unsplit_list(body: str):
    elements = partition_md(
        text=f"~~~\n- b\n~~~\n\nNotes:\n{body}\n\n  more about b", languages=[""]
    )
    assert [e.text for e in elements][-1] == "more about b"
    assert elements[-1].category == "UncategorizedText"


def test_nested_indent_keeps_genuine_sibling_that_appears_in_fence():
    elements = partition_md(
        text="~~~\n- b\n~~~\n\n- a\n  - b\n\n    more about b\n  - c", languages=[""]
    )
    assert [(e.text, e.metadata.category_depth) for e in elements if e.category == "ListItem"] == [
        ("a", 1),
        ("b", 2),
        ("c", 2),
    ]
    a, b, c = [e for e in elements if e.category == "ListItem"]
    assert b.metadata.parent_id == c.metadata.parent_id == a.id
    paragraph = next(e for e in elements if e.text == "more about b")
    assert paragraph.category == "UncategorizedText"
    assert paragraph.metadata.parent_id == b.id


@pytest.mark.parametrize("quote", ["> Note", "> Note\ncontinued", "> ~~~\n> sample\n> ~~~"])
@pytest.mark.parametrize("separated", [False, True])
@pytest.mark.parametrize(
    ("tail", "category", "content"),
    [("more about a", "UncategorizedText", "more about a"), ("- b", "ListItem", "b")],
)
def test_nested_indent_after_blockquote(
    quote: str, separated: bool, tail: str, category: str, content: str
):
    separator = "\n\n" if separated else "\n"
    elements = partition_md(text=f"{quote}{separator}- a\n\n  {tail}", languages=[""])
    item, following = elements[-2:]

    assert (item.category, item.text, item.metadata.category_depth) == ("ListItem", "a", 1)
    assert item.metadata.parent_id is None
    assert (following.category, following.text) == (category, content)
    assert following.metadata.parent_id == (item.id if separated else None)
    if category == "ListItem":
        assert following.metadata.category_depth == (2 if separated else 1)
    else:
        assert following.metadata.category_depth is None


def test_nested_indent_heading_ends_blockquote():
    elements = partition_md(text="> Note\n# Heading\n- a\n\n  - b", languages=[""])
    parent, child = elements[-2:]
    assert child.metadata.category_depth == 2
    assert child.metadata.parent_id == parent.id


def test_nested_indent_scans_each_block_once(mocker: MockFixture):
    from unstructured.partition import md

    parser = Markdown()
    finder = md._CodeLineFinder(parser, {"unrelated code"})
    lines = ["# Heading", "Notes:", "- a"] * 50
    scan = mocker.spy(md, "_bare_line")
    md._NestedListIndenter(parser, finder).run(lines)

    assert scan.call_count <= len(lines)


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("indent", ["", "  "])
@pytest.mark.parametrize("continuation", ["", "\n        - still code"])
def test_nested_indent_separates_item_after_code(gap: str, indent: str, continuation: str):
    text = f"- a\n  - b\n\n        make build{continuation}{gap}{indent}- c"
    a, b, code, c = partition_md(text=text, languages=[""])

    assert (a.category, a.text, a.metadata.category_depth, a.metadata.parent_id) == (
        "ListItem",
        "a",
        1,
        None,
    )
    assert (b.category, b.text, b.metadata.category_depth, b.metadata.parent_id) == (
        "ListItem",
        "b",
        2,
        a.id,
    )
    expected = "make build\n- still code" if continuation else "make build"
    assert (code.category, code.text, code.metadata.parent_id) == ("CodeSnippet", expected, b.id)
    assert (c.category, c.text, c.metadata.category_depth, c.metadata.parent_id) == (
        "ListItem",
        "c",
        2 if indent else 1,
        a.id if indent else None,
    )


def test_nested_indent_keeps_loose_siblings_at_six_spaces():
    a, b, c = partition_md(text="- a\n      - b\n\n      - c", languages=[""])
    assert [(e.category, e.text, e.metadata.category_depth) for e in (a, b, c)] == [
        ("ListItem", "a", 1),
        ("ListItem", "b", 2),
        ("ListItem", "c", 2),
    ]
    assert b.metadata.parent_id == c.metadata.parent_id == a.id


def test_nested_indent_returns_to_outer_list_after_loose_siblings():
    a, b, c, d = partition_md(text="- a\n      - b\n\n      - c\n- d", languages=[""])
    assert b.metadata.parent_id == c.metadata.parent_id == a.id
    assert (d.category, d.text, d.metadata.category_depth, d.metadata.parent_id) == (
        "ListItem",
        "d",
        1,
        None,
    )


def test_nested_indent_keeps_six_space_code_after_a_blank():
    a, code = partition_md(text="- a\n\n      - b\n      - c", languages=[""])
    assert (code.category, code.text, code.metadata.parent_id) == ("CodeSnippet", "- b\n- c", a.id)


@pytest.mark.parametrize(
    ("line", "category", "expected"),
    [
        ("lazy", "UncategorizedText", "para lazy"),
        ("    hanging continuation", "NarrativeText", "para hanging continuation"),
    ],
)
def test_nested_indent_separates_item_after_wrapped_paragraph(
    line: str, category: str, expected: str
):
    elements = partition_md(text=f"- a\n\n  para\n{line}\n  - b", languages=[""])
    assert [(e.category, e.text, e.metadata.category_depth) for e in elements] == [
        ("ListItem", "a", 1),
        (category, expected, None),
        ("ListItem", "b", 2),
    ]
    parent, paragraph, child = elements
    assert paragraph.metadata.parent_id == child.metadata.parent_id == parent.id


def test_nested_indent_keeps_indented_heading_in_quote():
    elements = partition_md(text="> Note\n  ## H\n- a\n\n  more about a", languages=[""])
    assert [(e.category, e.text) for e in elements] == [
        ("UncategorizedText", "Note ## H"),
        ("ListItem", "a"),
        ("UncategorizedText", "more about a"),
    ]
    assert elements[-1].metadata.parent_id is None


def test_nested_indent_column_zero_heading_starts_new_section():
    elements = partition_md(text="> Note\n## H\n- a\n\n  more about a", languages=[""])
    assert [(e.category, e.text) for e in elements] == [
        ("UncategorizedText", "Note"),
        ("Title", "H"),
        ("ListItem", "a"),
        ("UncategorizedText", "more about a"),
    ]
    assert elements[-1].metadata.parent_id == elements[-2].id


@pytest.mark.parametrize("gap", ["", "\n"])
@pytest.mark.parametrize("indent", [2, 4])
@pytest.mark.parametrize(
    ("block", "content"), [("```\ncode\n```", "code"), ("<div>inside</div>", "inside")]
)
def test_nested_indent_preserves_block_owner(gap: str, indent: int, block: str, content: str):
    body = "\n".join(" " * indent + line for line in block.splitlines())
    elements = partition_md(text=f"- a\n  - b\n{gap}{body}\n{gap}  - c", languages=[""])
    assert [(e.text, e.metadata.category_depth) for e in elements] == [
        ("a", 1),
        ("b", 2),
        (content, None),
        ("c", 2),
    ]
    a, b, paragraph, c = elements
    assert b.metadata.parent_id == c.metadata.parent_id == a.id
    assert paragraph.metadata.parent_id == (b if indent == 4 else a).id


@pytest.mark.parametrize(
    ("tail", "category", "content"),
    [("more about x", "UncategorizedText", "more about x"), ("- more", "ListItem", "more")],
)
def test_nested_indent_ignores_markers_in_table(tail: str, category: str, content: str):
    table, after = partition_md(
        text=f"| a | b |\n|---|---|\n| 1 | 2 |\n- x\n\n  {tail}", languages=[""]
    )
    assert (table.category, table.text) == ("Table", "a b 1 2 - x")
    assert (after.category, after.text, after.metadata.parent_id) == (category, content, None)


def test_nested_indent_recognizes_real_list_after_table():
    table, parent, child = partition_md(
        text="| a | b |\n|---|---|\n| 1 | 2 |\n\n- x\n\n  - more", languages=[""]
    )
    assert table.category == "Table"
    assert (parent.text, child.text, child.metadata.category_depth) == ("x", "more", 2)
    assert child.metadata.parent_id == parent.id


@pytest.mark.parametrize("start", ["para", "- b", "1. b"])
@pytest.mark.parametrize(
    "tail",
    [
        "# Next\nbody",
        "#5154 notes\nbody",
        "***\nbody",
        "___\nbody",
        "- - -\nbody",
        "> Quote text",
        "| a | b |\n|---|---|\n| 1 | 2 |",
    ],
)
def test_shifted_block_ends_before_outer_block(start: str, tail: str):
    _assert_outer_block(start, tail)


@pytest.mark.parametrize("start", ["line one", "- line one"])
def test_shifted_multiline_block_ends_before_dash_rule(start: str):
    _assert_outer_block(f"{start}\n  line two", "---\nbody")


def _assert_outer_block(start: str, tail: str):
    from unstructured.partition import md

    # Heading metadata can hide an incorrectly nested heading in the intermediate HTML.
    def render(separator: str):
        return markdown.markdown(
            f"- a\n\n  {start}{separator}{tail}",
            extensions=["tables", md._ListOrTableAfterTextExtension()],
        )

    assert render("\n") == render("\n\n")

    def structure(separator: str):
        elements = partition_md(text=f"- a\n\n  {start}{separator}{tail}", languages=[""])
        parents = {e.id: e.text for e in elements}
        return [(e.category, e.text, parents.get(e.metadata.parent_id)) for e in elements]

    assert structure("\n") == structure("\n\n")


@pytest.mark.parametrize("start", ["para", "- b"])
@pytest.mark.parametrize(("underline", "tag"), [("===", "h1"), ("---", "h2")])
def test_shifted_setext_heading_ends_before_outer_text(start: str, underline: str, tag: str):
    from unstructured.partition import md

    heading = f"- a\n\n  {start}\n{underline}"

    def render(text: str):
        return markdown.markdown(text, extensions=[md._ListOrTableAfterTextExtension()])

    assert f"<{tag}>{start}</{tag}>" in render(heading)
    text = heading + "\nbody"
    assert render(text) == render(heading) + "\n<p>body</p>"
    item, title, body = partition_md(text=text, languages=[""])
    assert (item.text, title.text, body.text) == ("a", start, "body")
    assert title.metadata.parent_id is None
    assert body.metadata.parent_id == title.id


@pytest.mark.parametrize("start", ["  para", "      code"])
@pytest.mark.parametrize(("underline", "expected"), [("---", "body"), ("===", "=== body")])
def test_inserted_separator_does_not_turn_a_nested_item_into_a_heading(
    start: str, underline: str, expected: str
):
    text = f"- a\n\n{start}\n  - b\n{underline}\nbody"
    parent, previous, child, following = partition_md(text=text, languages=[""])
    assert previous.metadata.parent_id == parent.id
    assert (child.category, child.text, child.metadata.category_depth) == ("ListItem", "b", 2)
    assert child.metadata.parent_id == parent.id
    assert (following.category, following.text) == ("UncategorizedText", expected)
    assert following.metadata.parent_id is None


@pytest.mark.parametrize("tail", ["lazy", "===", "---"])
def test_shifted_paragraph_keeps_continuation(tail: str):
    from unstructured.partition import md

    parser = Markdown()
    finder = md._CodeLineFinder(parser, set())
    lines = ["- a", "", "  para", tail]
    assert md._NestedListIndenter(parser, finder).run(lines) == ["- a", "", "    para", tail]


@pytest.mark.parametrize("size", [32, 128])
def test_shifted_paragraph_table_work_is_linear(mocker: MockFixture, size: int):
    from unstructured.partition import md

    parser = Markdown(extensions=["tables"])
    finder = md._CodeLineFinder(parser, set())
    lines = ["| a |", "|-|"] * size + ["plain text"]
    check = mocker.spy(parser.parser.blockprocessors["table"], "test")
    assert md._NestedListIndenter(parser, finder).run(lines) == lines
    assert sum(call.args[1].count("\n") + 1 for call in check.call_args_list) <= 6 * len(lines)


@pytest.mark.parametrize("marker", ["-", "1."])
@pytest.mark.parametrize("blank_lines", [1, 2, 3])
@pytest.mark.parametrize("extra_indent", [0, 2])
@pytest.mark.parametrize("nested", [False, True])
def test_nested_indent_keeps_fence_shift_across_blanks(
    marker: str, blank_lines: int, extra_indent: int, nested: bool
):
    indent = " " * (len(marker) + 1)
    tail_indent = indent if nested else ""
    next_marker = "2." if marker == "1." and not nested else marker
    gap = "\n" * (blank_lines + 1)
    text = (
        f"{marker} a\n\n{indent}```yaml\n{indent}key:{gap}"
        f"{indent}{' ' * extra_indent}nested: 1\n{indent}```\n"
        f"{tail_indent}{next_marker} b\n{tail_indent}{indent}{marker} c"
    )
    a, opening, closing, b, c = partition_md(text=text, languages=[""])
    assert [
        (e.category, e.text, e.metadata.category_depth) for e in (a, opening, closing, b, c)
    ] == [
        ("ListItem", "a", 1),
        ("UncategorizedText", "```yaml key:", None),
        ("NarrativeText", "nested: 1 ```", None),
        ("ListItem", "b", 2 if nested else 1),
        ("ListItem", "c", 3 if nested else 2),
    ]
    assert a.metadata.parent_id is None
    assert opening.metadata.parent_id == closing.metadata.parent_id == a.id
    assert b.metadata.parent_id == (a.id if nested else None)
    assert c.metadata.parent_id == b.id


@pytest.mark.parametrize(("marker", "sibling"), [("-", "-"), ("1.", "2.")])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# install deps\npip install x", [("NarrativeText", "bash # install deps pip install x")]),
        (
            "\nlabel\n---",
            [("UncategorizedText", "```bash"), ("UncategorizedText", "label --- ```")],
        ),
        (
            "\nlabel\n===",
            [("UncategorizedText", "```bash"), ("UncategorizedText", "label === ```")],
        ),
        ("- foo\n> hi", [("UncategorizedText", "bash - foo > hi")]),
        ("\n\n- x", [("UncategorizedText", "bash - x")]),
    ],
)
def test_nested_indent_keeps_markdown_syntax_inside_moved_fence(
    marker: str, sibling: str, gap: str, nested: bool, body: str, expected: list[tuple[str, str]]
):
    prefix = "- Parent\n" if nested else ""
    offset = "  " if nested else ""
    indent = offset + " " * (len(marker) + 1)
    fence = "\n".join(
        indent + line if line else "" for line in f"```bash\n{body}\n```".splitlines()
    )
    text = f"{prefix}{offset}{marker} Install:{gap}{fence}{gap}{offset}{sibling} Run"

    elements = partition_md(text=text, languages=[""])
    parent_id = elements[0].id if nested else None
    owner, *code, following = elements[1:] if nested else elements
    assert (owner.category, owner.text) == ("ListItem", "Install:")
    assert (following.category, following.text) == ("ListItem", "Run")
    assert owner.metadata.parent_id == following.metadata.parent_id == parent_id
    assert [(e.category, e.text) for e in code] == expected
    assert all(e.metadata.parent_id == owner.id for e in code)


@pytest.mark.parametrize(("marker", "sibling"), [("-", "-"), ("1.", "2.")])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("tail", ["outer", "inside", "sibling", "heading", "quote"])
def test_moved_fence_boundary(marker: str, sibling: str, gap: str, nested: bool, tail: str):
    prefix = "- Parent\n" if nested else ""
    offset = "  " if nested else ""
    indent = offset + " " * (len(marker) + 1)
    suffix = {
        "outer": "Then run it.",
        "inside": indent + "Then run it.",
        "sibling": offset + sibling + " Next",
        "heading": "# Next",
        "quote": "> ```\n> quoted\n> ```",
    }[tail]
    text = (
        f"{prefix}{offset}{marker} Install:{gap}"
        f"{indent}```bash\n{indent}pip install x\n{indent}```\n{suffix}"
    )
    elements = partition_md(text=text, languages=[""])
    owner, code, following = elements[1:] if nested else elements
    parent_id = elements[0].id if nested else None
    assert (owner.category, owner.text, owner.metadata.parent_id) == (
        "ListItem",
        "Install:",
        parent_id,
    )
    assert (code.category, code.text, code.metadata.parent_id) == (
        "UncategorizedText",
        "bash pip install x",
        owner.id,
    )
    assert (following.category, following.text, following.metadata.parent_id) == {
        "outer": ("NarrativeText", "Then run it.", None),
        "inside": ("NarrativeText", "Then run it.", owner.id),
        "sibling": ("ListItem", "Next", parent_id),
        "heading": ("Title", "Next", None),
        "quote": ("NarrativeText", "quoted", None),
    }[tail]


def test_moved_fence_boundary_before_quoted_fence():
    item, code, quote = partition_md(
        text="- a\n\n  ```\n  x\n  ```\n> ```\n> quoted\n> ```", languages=[""]
    )
    assert (code.category, code.text, code.metadata.parent_id) == ("CodeSnippet", "x", item.id)
    assert (quote.category, quote.text, quote.metadata.parent_id) == (
        "NarrativeText",
        "quoted",
        None,
    )


def test_moved_fence_boundary_returns_to_parent():
    root, child, first, second, tail = partition_md(
        text="- root\n  - a\n    ```\n    x\n    ```\n  ```\n  y\n  ```\n- b", languages=[""]
    )
    assert child.metadata.parent_id == root.id
    assert (first.category, first.text, first.metadata.parent_id) == ("CodeSnippet", "x", child.id)
    assert (second.category, second.text, second.metadata.parent_id) == (
        "CodeSnippet",
        "y",
        root.id,
    )
    assert (tail.category, tail.text, tail.metadata.parent_id) == ("ListItem", "b", None)


@pytest.mark.parametrize("marker", ["-", "1."])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("quote", ["> ", "> > "])
@pytest.mark.parametrize("body", ["x", "# heading", "- literal", "> value"])
def test_moved_quoted_fence(marker: str, nested: bool, gap: str, quote: str, body: str):
    prefix = "- root\n  " if nested else ""
    indent = " " * (2 * nested + len(marker) + 1)
    start = indent + quote
    text = f"{prefix}{marker} a{gap}{start}```\n{start}{body}\n{start}```\n{indent}- b"
    elements = partition_md(text=text, languages=[""])
    item, code, child = elements[1:] if nested else elements
    assert item.metadata.parent_id == (elements[0].id if nested else None)
    assert (code.category, code.text, code.metadata.parent_id) == ("CodeSnippet", body, item.id)
    assert (child.category, child.text, child.metadata.parent_id) == ("ListItem", "b", item.id)


@pytest.mark.parametrize("inside", [True, False])
@pytest.mark.parametrize("html", [True, False])
def test_shifted_paragraph_protected_block(inside: bool, html: bool):
    indent = "  " if inside else ""
    block = "<pre>quoted code</pre>" if html else "> ```\n> quoted code\n> ```"
    text = "- a\n\n  para\n" + indent + block.replace("\n", "\n" + indent)
    item, para, code = partition_md(text=text, languages=[""])
    assert (para.category, para.text, para.metadata.parent_id) == (
        "UncategorizedText",
        "para",
        item.id,
    )
    assert (code.category, code.text, code.metadata.parent_id) == (
        "CodeSnippet" if html or inside else "NarrativeText",
        "quoted code",
        item.id if inside else None,
    )


def test_outer_quoted_fence_after_shifted_paragraph():
    # A single character can disappear in partition_html; check the intermediate HTML too.
    _assert_outer_block("para", "> ```\n> q\n> ```")


def test_moved_quoted_fence_with_language():
    item, code, child = partition_md(
        text="- a\n  > ```py\n  > print(1)\n  > ```\n  - b", languages=[""]
    )
    assert (code.category, code.text, code.metadata.parent_id) == (
        "UncategorizedText",
        "py print(1)",
        item.id,
    )
    assert child.metadata.parent_id == item.id


@pytest.mark.parametrize("marker", ["-", "1."])
@pytest.mark.parametrize("nested", [False, True])
def test_table_after_shifted_paragraph(marker: str, nested: bool):
    prefix = "- root\n  " if nested else ""
    indent = " " * (2 * nested + len(marker) + 1)
    rows = ["| key | value |", "|-----|-------|", "| a   | 1     |"]
    text = f"{prefix}{marker} Option A\n\n{indent}Supported values:\n"
    elements = partition_md(text=text + "\n".join(indent + row for row in rows), languages=[""])
    owner, para, table = elements[1:] if nested else elements
    assert owner.metadata.parent_id == (elements[0].id if nested else None)
    assert para.text == "Supported values:"
    assert para.metadata.parent_id == owner.id
    assert (table.category, table.text, table.metadata.parent_id) == (
        "Table",
        "key value a 1",
        owner.id,
    )
    assert table.metadata.text_as_html is not None
    assert "<td>a</td><td>1</td>" in table.metadata.text_as_html


@pytest.mark.parametrize("start", ["  para", "  - b", "  ```\n  x\n  ```"])
@pytest.mark.parametrize(("underline", "expected"), [("---", "body"), ("===", "=== body")])
def test_unshifted_sibling_before_underline(start: str, underline: str, expected: str):
    text = f"- a\n\n{start}\n- c\n{underline}\nbody"
    root, previous, sibling, tail = partition_md(text=text, languages=[""])
    assert previous.metadata.parent_id == root.id
    assert (sibling.category, sibling.text, sibling.metadata.parent_id) == ("ListItem", "c", None)
    assert (tail.category, tail.text, tail.metadata.parent_id) == (
        "UncategorizedText",
        expected,
        None,
    )


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ("| key |\n  |---|\n  | a |", "key a"),
        ("| key | value |\n  |---|---|\n  | a | 1 |", "key value a 1"),
    ],
)
def test_moved_table_ends_before_outer_text(rows: str, expected: str):
    owner, para, table, tail = partition_md(
        text=f"- a\n\n  para\n  {rows}\nThen run it.", languages=[""]
    )
    assert para.metadata.parent_id == owner.id
    assert (table.category, table.text, table.metadata.parent_id) == ("Table", expected, owner.id)
    assert (tail.text, tail.metadata.parent_id) == ("Then run it.", None)
