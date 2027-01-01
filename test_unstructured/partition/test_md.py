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
from markdown.extensions.fenced_code import FencedBlockPreprocessor, FencedCodeExtension
from markdown.postprocessors import Postprocessor
from markdown.preprocessors import Preprocessor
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
from unstructured.partition.md import (
    _bare_line,
    _CodeLineFinder,
    _ListOrTableAfterTextExtension,
    _RawHtmlAutolinks,
    partition_md,
)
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
    assert " ".join(code.split()) in " ".join(" ".join(e.text for e in elements).split())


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
    text = "```\ncode\n````\n\nThen:\n\n```\nfiles\n- a\n- b\n```"

    elements = partition_md(text=text, extensions=["fenced_code", extension], languages=[""])

    assert [e.text for e in elements] == ["code", "Then:", "files\n- a\n- b"]
    assert [elements[0].category, elements[2].category] == [ElementType.CODE_SNIPPET] * 2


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
        "Steps:\n1. Add this:\n   ```yaml\n   services:\n   - web\n   ```\n2. Run it",
        "* * *\n  ```js title='a.js'\n/*\n- b\n\n*/\n```",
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
        "list-with-a-list-in-its-code",
        "after-a-thematic-break",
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


@pytest.mark.parametrize("fence", ["```", "~~~~"])
@pytest.mark.parametrize(
    "info",
    [
        'python title="app.py"',
        "js {1,3}",
        "python:app.py",
        "diff js",
        'python linenums="1"',
        "sh $ x",
    ],
)
def test_partition_md_reads_a_code_fence_with_text_after_the_language(fence: str, info: str):
    text = (
        f"# Install\n\n{fence}{info}\ndef f():\n    # one\n    return 1\n{fence}\n\n"
        f"## Run it\n\nStart the server.\n\n{fence}bash\nnpm start\n{fence}\n"
    )

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.TITLE, "Install"),
        (ElementType.CODE_SNIPPET, "def f():\n    # one\n    return 1"),
        (ElementType.TITLE, "Run it"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]


def test_partition_md_keeps_a_fence_shown_inside_a_code_block_as_written():
    text = '````md title="a.md"\n```py title="b.py"\nx = 1\n```\n````\n'

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, '```py title="b.py"\nx = 1\n```')
    ]


@pytest.mark.parametrize("closing_fence", ["  ```", "````", " `````  "])
def test_partition_md_closes_a_code_fence_with_an_indented_or_longer_one(closing_fence: str):
    text = (
        f'```py title="a.py"\nx = 1\n{closing_fence}\n\n'
        "## Next\n\nStart the server.\n\n```bash\nnpm start\n```\n"
    )

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, "x = 1"),
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]


def test_partition_md_closes_a_plain_code_fence_with_an_indented_one_before_a_later_block():
    """The later block's closing fence is rewritten, so it must not close the first block."""
    text = '```bash\nnpm i\n  ```\n\n## Next\n\nStart the server.\n\n```js title="a.js"\nx\n  ```\n'

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, "npm i"),
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "x"),
    ]


def test_partition_md_keeps_a_fence_inside_a_block_closed_by_an_indented_one_as_written():
    text = '```python\n```js title="inner.js"\nx = 1\n  ```\n'

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, '```js title="inner.js"\nx = 1')
    ]


def test_partition_md_does_not_open_a_block_at_the_closing_fence_of_an_indented_one():
    text = (
        "  ```bash\nnpm i\n```\n\n## Next\n\nStart the server.\n\n  ```\n  npm start\n  ```\n\n"
        '## Last\n\nStop the server.\n\n```sh title="stop.sh"\nnpm stop\n```\n'
    )

    elements = partition_md(text=text)

    # -- the indented blocks stay text, see #5033 --
    assert [(e.category, e.text) for e in elements] == [
        (ElementType.UNCATEGORIZED_TEXT, "bash npm i"),
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.NARRATIVE_TEXT, "npm start"),
        (ElementType.TITLE, "Last"),
        (ElementType.NARRATIVE_TEXT, "Stop the server."),
        (ElementType.CODE_SNIPPET, "npm stop"),
    ]


@pytest.mark.parametrize(
    "stray",
    [
        "  ```bash\nnpm i\n```",
        "  ````md\n```js\nx = 1\n```\n````",
        "<!--\n```bash\nnpm i\n-->",
        "<pre>\n```bash\nnpm i\n</pre>",
        # -- the second line would end the block if only the first one were left alone --
        "<!--\n~~~\n```\n-->",
    ],
)
@pytest.mark.parametrize("n_strays", [1, 2])
def test_partition_md_does_not_pair_a_stray_fence_with_a_block_after_a_rewritten_one(
    stray: str, n_strays: int
):
    blocks = (
        '\n\n## Configure\n\n```yaml title="config.yml"\nport: 80\n```\n\n'
        "## Run\n\nStart the server.\n\n```bash\nnpm start\n```\n\n"
    )

    elements = partition_md(text=(stray + blocks) * n_strays)

    expected = [
        (ElementType.TITLE, "Configure"),
        (ElementType.CODE_SNIPPET, "port: 80"),
        (ElementType.TITLE, "Run"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]
    actual = [(e.category, e.text) for e in elements]
    assert actual[-5:] == expected
    assert [e for e in actual if e in expected] == expected * n_strays


def test_partition_md_keeps_a_fence_in_a_details_element_with_a_blank_line_in_its_code():
    """The code goes on after the blank line, although the raw HTML ends there."""
    text = (
        "<details>\n```bash\nnpm i\n\nnpm t\n```\n</details>\n\n"
        "## Run\n\nStart the server.\n\n```bash\nnpm start\n```\n"
    )

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, "npm i\n\nnpm t"),
        (ElementType.TITLE, "Run"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]


@pytest.mark.parametrize(
    ("start", "first_code"),
    [
        # -- the comment ends at the arrow, so the closing fence looks like an opening one --
        ("<!--\n```mermaid\ngraph TD\nA --> B\n```\n-->", []),
        ("<?php\necho 1;\n\n```php\n$x ?> $y\n```\n?>", []),
        # -- the comment ends in the code, and the closing fence is in the `<div>` after it --
        (
            '<!--\n```html\n<!-- header -->\n<div class="x">\n</div>\n```\n-->',
            [],
        ),
        # -- a title does not make the block any less complete --
        ('<!--\n```py title="old.py"\nx = 1\n```\n-->\n\n```\ny = 2\n```', ["y = 2"]),
        (
            '```yaml title="a.yml"\nport: 80\n```\n\n'
            '<details>\n```py title="old.py"\nx = 1\n```\n</details>',
            ["port: 80"],
        ),
        # -- a block before the unclear one, whose closing fence `fenced_code` could pair with it --
        (
            '```yaml title="a.yml"\nport: 80\n```\n\nText.\n\n'
            "<details>\n```bash\nnpm i\n\nnpm t\n```\n</details>",
            ["port: 80", "npm i\n\nnpm t"],
        ),
    ],
)
def test_partition_md_does_not_read_text_as_code_after_a_block_with_an_unclear_end(
    start: str, first_code: list[str]
):
    text = f"{start}\n\n## Next\n\nSome prose.\n\n```bash\nnpm start\n```\n"

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements][-3:] == [
        (ElementType.TITLE, "Next"),
        (ElementType.UNCATEGORIZED_TEXT, "Some prose."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]
    assert [e.text for e in elements if e.category == ElementType.CODE_SNIPPET] == [
        *first_code,
        "npm start",
    ]


def test_partition_md_does_not_pair_a_stray_fence_with_a_plain_block():
    text = "  ```bash\nnpm i\n```\n\nSome prose.\n\n```\nnpm start\n```\n"

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements][-2:] == [
        (ElementType.UNCATEGORIZED_TEXT, "Some prose."),
        (ElementType.CODE_SNIPPET, "npm start"),
    ]


@pytest.mark.parametrize(
    ("info", "expected"), [("", ["npm i\n\nnpm t"]), (' title="install.sh"', [])]
)
def test_partition_md_leaves_the_list_after_a_details_element_with_code_in_place(
    info: str, expected: list[str]
):
    text = (
        f"<details>\n```bash{info}\nnpm i\n\nnpm t\n```\n</details>\n\n"
        "1. Install it:\n\n   ```sh\n   npm i\n   ```\n\n## Next\n"
    )

    elements = partition_md(text=text)

    assert [e.text for e in elements if e.category == ElementType.CODE_SNIPPET] == expected
    assert (elements[-1].category, elements[-1].text) == (ElementType.TITLE, "Next")


@pytest.mark.parametrize(
    "raw_html",
    [
        # -- a title, so that `fenced_code` does not read the block at all --
        '<details>\n```bash title="a.sh"\nnpm i\n\nnpm t\n```\n</details>',
        # -- a comment that never ends --
        "<!--\n```\nnpm i",
    ],
)
def test_fence_preprocessor_leaves_the_document_as_it_is_from_a_line_outside_of_a_block(
    raw_html: str,
):
    """Without this, the closing fence of the first block pairs with the one in the raw HTML.

    If only the first block was changed, that one would pair with a later fence instead.
    """
    text = (
        f'```yaml title="a.yml"\nport: 80\n```\n\nText.\n\n{raw_html}\n\n## Next\n\n```\nx\n```\n'
    )

    md = markdown.Markdown(extensions=["fenced_code", _ListOrTableAfterTextExtension()])
    unchanged = markdown.Markdown(extensions=["fenced_code"])

    assert md.convert(text) == unchanged.convert(text)


@pytest.mark.parametrize("start", ["<?php", "<![CDATA[", "<!DOCTYPE html"])
def test_code_line_finder_does_not_read_the_rest_as_raw_html_when_it_never_ends(start: str):
    """Some versions of Python read the rest as raw HTML, so this doesn't look at the elements."""
    code_lines: set[str] = set()
    finder = _CodeLineFinder(markdown.Markdown(), code_lines)

    finder.run([start, "echo 1;", "", "Fruit:", "- apple", "- pear"])
    assert code_lines == set()

    finder.run([start, "echo 1;", "", "Fruit:", "]]> ?>", "- pear"])
    assert code_lines == {_bare_line(start), "echo 1;", "", "Fruit:", "]]> ?"}


@pytest.mark.parametrize(("start", "end"), [("<!--", "-->"), ("<pre>", "</pre>")])
@pytest.mark.parametrize(
    "block", ["````\nindependent\n````", '```py title="a.py"\nindependent\n```']
)
def test_partition_md_does_not_open_a_block_in_raw_html(start: str, end: str, block: str):
    text = f"{start}\n```bash\n{end}\n\n## Visible\n\nStart the server.\n\n{block}\n"

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements[-3:]] == [
        (ElementType.TITLE, "Visible"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "independent"),
    ]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("<![CDATA[", "]]>"),
        ("<?php", "?>"),
        ("<!DOCTYPE html", ">"),
        ("   <![CDATA[ a > b", "c ]]> d"),
        ("<?php $a->b();", "$c ?> d"),
    ],
)
@pytest.mark.parametrize("info", ["", 'py title="a.py"'])
def test_partition_md_does_not_read_a_code_fence_in_other_raw_html(start: str, end: str, info: str):
    """`info` is for the block after the raw HTML. The one in it has a title."""
    raw_html = f'{start}\n```py title="raw.py"\nraw = 1\n  ```\n{end}'
    text = f"{raw_html}\n\n## Next\n\nStart the server.\n\n```{info}\nx = 1\n```\n"
    raw_html_seen: list[str] = []

    class RawHtmlExtension(Extension):
        def extendMarkdown(self, md: markdown.Markdown) -> None:
            class RawHtmlPostprocessor(Postprocessor):
                def run(self, text: str) -> str:
                    raw_html_seen.extend(md.htmlStash.rawHtmlBlocks)
                    return text

            md.postprocessors.register(RawHtmlPostprocessor(md), "raw_html_seen", 0)

    elements = partition_md(text=text, extensions=["fenced_code", RawHtmlExtension()])

    assert [(e.category, e.text) for e in elements[-3:]] == [
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "x = 1"),
    ]
    assert [e for e in elements if e.category == ElementType.CODE_SNIPPET] == [elements[-1]]
    assert any('```py title="raw.py"\nraw = 1\n  ```' in block for block in raw_html_seen)


def test_partition_md_does_not_make_many_short_blocks_longer_because_of_other_fences(
    monkeypatch: pytest.MonkeyPatch,
):
    """Every fence length up to 300 is in the first block, which none of the others depend on."""
    fences = "\n".join("`" * n for n in range(3, 301))
    block = '```py title="a.py"\nx = 1\n```\n\n'
    text = f"~~~\n{fences}\n~~~\n\n{block * 500}"
    lengths: list[int] = []
    run = FencedBlockPreprocessor.run

    def run_and_record_length(self: FencedBlockPreprocessor, lines: list[str]) -> list[str]:
        lengths.append(len("\n".join(lines)))
        return run(self, lines)

    monkeypatch.setattr(FencedBlockPreprocessor, "run", run_and_record_length)

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [fences] + ["x = 1"] * 500
    # -- the last call is for the whole document, after the blocks are stored --
    assert len(lengths) == 501
    assert lengths[-1] <= len(text)


@pytest.mark.parametrize("priority", [25, 25.5, 27])
@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("```py", "```"),
        ('```py title="a.py"', "```"),
        ("```py", "````"),
        ("```py", "  ```"),
    ],
)
def test_partition_md_runs_another_preprocessor_on_every_code_block_before_storing_it(
    opening: str, closing: str, priority: float
):
    """The other preprocessor also adds a line before the block, which moves all lines after it."""
    n_runs = 0

    class SecretPreprocessor(Preprocessor):
        def run(self, lines: list[str]) -> list[str]:
            nonlocal n_runs
            n_runs += 1
            return ["Intro.", "", *(line.replace("SECRET", "xxx") for line in lines)]

    class SecretExtension(Extension):
        def extendMarkdown(self, md: markdown.Markdown) -> None:
            md.preprocessors.register(SecretPreprocessor(md), "secret", priority)

    elements = partition_md(
        text=f"Use SECRET.\n\n{opening}\nkey = SECRET\n{closing}\n\nThen start the server.\n",
        # -- with the same priority, the one that is registered first runs first --
        extensions=[SecretExtension(), "fenced_code"],
    )

    assert n_runs == 1
    assert [(e.category, e.text) for e in elements] == [
        (ElementType.UNCATEGORIZED_TEXT, "Intro."),
        (ElementType.UNCATEGORIZED_TEXT, "Use xxx."),
        (ElementType.CODE_SNIPPET, "key = xxx"),
        (ElementType.NARRATIVE_TEXT, "Then start the server."),
    ]


def test_partition_md_runs_a_preprocessor_named_fence_from_another_extension():
    class FencePreprocessor(Preprocessor):
        def run(self, lines: list[str]) -> list[str]:
            return [line.replace("NAME", "app") for line in lines]

    class FenceExtension(Extension):
        def extendMarkdown(self, md: markdown.Markdown) -> None:
            md.preprocessors.register(FencePreprocessor(md), "fence", 28)

    elements = partition_md(
        text='Run NAME.\n\n```py title="a.py"\nimport NAME\n```\n',
        extensions=["fenced_code", FenceExtension()],
    )

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.NARRATIVE_TEXT, "Run app."),
        (ElementType.CODE_SNIPPET, "import app"),
    ]


def test_partition_md_closes_a_markdown_example_at_an_indented_fence_in_it():
    """As in CommonMark, an example with a fence in it needs a longer fence around it."""
    example = "1. Install it:\n\n   ```sh\n   npm i\n   ```\n\n2. Run it."
    after = "\n\n## Next\n\nStart the server.\n\n```\nx = 1\n```\n"

    short = partition_md(text=f'```md title="a.md"\n{example}\n```{after}')
    long = partition_md(text=f'````md title="a.md"\n{example}\n````{after}')

    assert [(e.category, e.text) for e in short] == [
        (ElementType.CODE_SNIPPET, "1. Install it:\n\n   ```sh\n   npm i"),
        (ElementType.LIST_ITEM, "Run it."),
        # -- the example's own closing fence now starts a block --
        (ElementType.CODE_SNIPPET, "## Next\n\nStart the server.\n"),
        (ElementType.UNCATEGORIZED_TEXT, "x = 1 ```"),
    ]
    assert [(e.category, e.text) for e in long] == [
        (ElementType.CODE_SNIPPET, example),
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "x = 1"),
    ]


def test_partition_md_reads_a_code_fence_with_text_after_its_braces():
    text = (
        "```{.yaml} {1,3}\na:\n- b\n```\n\n## Next\n\nStart the server.\n\n```\nfiles\n- c\n```\n"
    )

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, "a:\n- b"),
        (ElementType.TITLE, "Next"),
        (ElementType.NARRATIVE_TEXT, "Start the server."),
        (ElementType.CODE_SNIPPET, "files\n- c"),
    ]


@pytest.mark.parametrize(
    "line", ["```{{ name }}``` renders {{ name }}", "```{ name }``` renders { name }"]
)
def test_partition_md_keeps_a_line_that_starts_with_inline_code_and_ends_in_a_brace(line: str):
    text = f"{line}\n\n## Install\n\nSome prose.\n\n```bash\nnpm i\n```\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements] == [
        line.replace("```", ""),
        "Install",
        "Some prose.",
        "npm i",
    ]
    assert elements[-1].category == ElementType.CODE_SNIPPET


@pytest.mark.parametrize(
    ("example", "code"),
    [
        ("````bash\nnpm i\n````", "npm i"),
        # -- the code of a list item is read as text --
        ("- Install it:\n\n  ```bash\n  npm i\n  ```", "bash npm i"),
    ],
)
def test_partition_md_keeps_a_line_that_starts_with_inline_code_and_has_its_only_brace_at_the_end(
    example: str, code: str
):
    line = "```{``` starts a block, and it ends at the matching }"
    text = f"{line}\n\n## Install\n\nSome prose.\n\n{example}\n"

    elements = partition_md(text=text)

    assert [e.text for e in elements][:3] == [line.replace("```", ""), "Install", "Some prose."]
    assert elements[-1].text == code


@pytest.mark.parametrize(
    "example", ["````bash\nnpm start\n````", "- Start it:\n\n  ```bash\n  npm start\n  ```"]
)
def test_partition_md_reads_a_code_fence_with_an_unquoted_backtick_in_its_braces(example: str):
    text = f"```{{.py title=`a`}}\nx = 1\n```\n\n## Next\n\nSome prose.\n\n{example}\n"

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements][:3] == [
        (ElementType.CODE_SNIPPET, "x = 1"),
        (ElementType.TITLE, "Next"),
        (ElementType.UNCATEGORIZED_TEXT, "Some prose."),
    ]


def test_partition_md_leaves_a_fence_in_raw_html_as_written_when_it_can_not_pair_with_another():
    text = '<pre>\n```js title="a.js"\nx = 1\n```\n</pre>\n\nSome prose.\n'

    html = markdown.markdown(text, extensions=["fenced_code", _ListOrTableAfterTextExtension()])

    assert html.startswith('<pre>\n```js title="a.js"\nx = 1\n```\n</pre>')


def test_partition_md_keeps_a_fence_inside_a_block_with_backticks_in_its_attributes():
    text = '````{.md title="`a`"}\n```py title="b.py"\nx = 1\n```\n````\n'

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.CODE_SNIPPET, '```py title="b.py"\nx = 1\n```')
    ]


@pytest.mark.parametrize("base", [Preprocessor, FencedBlockPreprocessor])
def test_partition_md_passes_the_whole_info_string_to_another_fence_extension(
    base: type[Preprocessor],
):
    """`pymdownx.superfences` registers its own `fenced_code_block`, which reads `title`."""
    seen: list[str] = []

    class OtherPreprocessor(base):
        def __init__(self, md: markdown.Markdown):
            Preprocessor.__init__(self, md)

        def run(self, lines: list[str]) -> list[str]:
            seen.extend(lines)
            return lines

    class OtherExtension(Extension):
        def extendMarkdown(self, md: markdown.Markdown) -> None:
            md.preprocessors.register(OtherPreprocessor(md), "fenced_code_block", 25)

    partition_md(text='```py title="app.py"\nx = 1\n```\n', extensions=[OtherExtension()])

    assert '```py title="app.py"' in seen


@pytest.mark.parametrize(
    ("text", "extensions"),
    [
        # -- code inside a line is not a fence, although it starts with three backticks --
        ("```npm run build``` builds it.\n\n```\nx = 1\n```\n", ["fenced_code"]),
        # -- nor is a fence that is never closed --
        ('```py title="a.py"\nx = 1\n', ["fenced_code"]),
        # -- no fence is read as code without `fenced_code` --
        ('```py title="a.py"\nx = 1\n```\n', ["tables"]),
    ],
)
def test_partition_md_leaves_other_lines_that_start_with_backticks_unchanged(
    text: str, extensions: list[str]
):
    elements = partition_md(text=text, extensions=extensions)

    assert [e.text for e in elements] == [
        e.text for e in partition_html(text=markdown.markdown(text, extensions=extensions))
    ]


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
