from __future__ import annotations

import io
import pathlib
from typing import Any
from unittest.mock import patch

import pytest
from markdown.extensions.fenced_code import FencedCodeExtension
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    assert_round_trips_through_JSON,
    example_doc_path,
    http_response,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import ElementType, Title
from unstructured.partition.md import partition_md
from unstructured.partition.utils.constants import UNSTRUCTURED_INCLUDE_DEBUG_METADATA


@pytest.mark.parametrize("marker", ["1.", "-"])
@pytest.mark.parametrize("separator", ["\n", "\n\n"])
def test_partition_md_recognizes_loose_and_tight_lists(marker: str, separator: str):
    text = separator.join(f"{marker} list item {word}." for word in ["one", "two", "three"])

    elements = partition_md(text=text, languages=[""])

    assert [e.category for e in elements] == ["ListItem"] * 3
    assert [e.text for e in elements] == [f"list item {word}." for word in ["one", "two", "three"]]
    assert [e.metadata.category_depth for e in elements] == [1, 1, 1]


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


def test_partition_md_from_url_reads_a_UTF_8_document_that_declares_no_charset():
    # -- `requests` decodes a `text/*` response without a charset as ISO-8859-1 --
    text = "It’s a naïve “quote” — 中文 … résumé"
    response = http_response(f"# Café menü\n\n{text}\n".encode("utf-8"), "text/markdown")

    with patch("unstructured.partition.md.safe_get", return_value=response):
        elements = partition_md(url="https://example.com/menu.md")

    assert [e.text for e in elements] == ["Café menü", text]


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


@pytest.mark.parametrize("indent", [3, 4])
def test_partition_md_reads_a_fenced_code_block_in_a_list_item(indent: int):
    code = "```bash\n# needs Node 20\nif x; then\n  npm ci\n\nfi\n```"
    code = "\n".join(" " * indent + line if line else "" for line in code.split("\n"))
    text = f"1. Install it:\n\n{code}\n\n2. Open the page.\n"

    elements = partition_md(text=text)

    assert [(e.category, e.text) for e in elements] == [
        (ElementType.LIST_ITEM, "Install it:"),
        (ElementType.CODE_SNIPPET, "# needs Node 20\nif x; then\n  npm ci\n\nfi"),
        (ElementType.LIST_ITEM, "Open the page."),
    ]
    assert partition_md(text=text, extensions=[FencedCodeExtension()]) == elements


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- no blank line before the fence --
        ("- a\n  ```\n  x < 1\n  ```\n- b\n", ["ListItem a", "CodeSnippet x < 1", "ListItem b"]),
        # -- the item starts with the fence --
        ("- ```sh\n  x\n  ```\n- b\n", ["CodeSnippet x", "ListItem b"]),
        # -- a nested list --
        (
            "- a\n    - b\n\n        ```\n        x\n        ```\n- c\n",
            ["ListItem a", "ListItem b", "CodeSnippet x", "ListItem c"],
        ),
        # -- tildes, and a longer fence around a shorter one --
        ("- a\n  ~~~\n  ```\n  ~~~\n", ["ListItem a", "CodeSnippet ```"]),
        ("- a\n  ````\n  ```\n  ````\n", ["ListItem a", "CodeSnippet ```"]),
        # -- up to three spaces do not need a list --
        ("a b\n\n   ```\n   x\n   ```\n", ["UncategorizedText a b", "CodeSnippet x"]),
        # -- four spaces outside a list are an indented code block --
        ("a b\n\n    ```\n    x\n    ```\n", ["UncategorizedText a b", "CodeSnippet ```\nx\n```"]),
        ("- a\n\nb c\n\n    ```\n", ["ListItem a", "UncategorizedText b c", "CodeSnippet ```"]),
        # -- a list in a code block, and code on one line --
        ("```\n- x\n  ```\n  y\n  ```\n```\n", ["CodeSnippet - x\n  ```\n  y\n  ```"]),
        ("- a\n  ```x``` b\n", ["ListItem a x b"]),
        # -- a fence that is never closed ends with its list item --
        (
            "- a\n\n  ```\n  x\n\nb c\n\n- d\n\n  ```\n  y\n  ```\n",
            [
                "ListItem a",
                "UncategorizedText ``` x",
                "UncategorizedText b c",
                "ListItem d",
                "CodeSnippet y",
            ],
        ),
    ],
)
def test_partition_md_indented_code_fences(text: str, expected: list[str]):
    assert [f"{e.category} {e.text}" for e in partition_md(text=text)] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- the text after the code and the items after it, in a list without blank lines --
        (
            "1. Run:\n   ```\n   x\n   ```\n   Then do X.\n2. b\n3. c\n",
            [
                "ListItem Run:",
                "CodeSnippet x",
                "NarrativeText Then do X.",
                "ListItem b",
                "ListItem c",
            ],
        ),
        (
            "- ```\n  x\n  ```\n  Then do X.\n- b\n",
            ["CodeSnippet x", "NarrativeText Then do X.", "ListItem b"],
        ),
        # -- a fence shown as an example: after a rule, a heading, a year, and in a list item --
        ("* * *\n\n    ```\n    x\n    ```\n", ["CodeSnippet ```\nx\n```"]),
        (
            "- a\n# T\n\n    ```\n    x\n    ```\n",
            ["ListItem a", "Title T", "CodeSnippet ```\nx\n```"],
        ),
        (
            "In\n1986. A year.\n\n    ```\n    x\n    ```\n",
            ["UncategorizedText In 1986. A year.", "CodeSnippet ```\nx\n```"],
        ),
        (
            "- a\n\n        ```\n        x\n          y\n        ```\n",
            ["ListItem a", "CodeSnippet ```\nx\n  y\n```"],
        ),
        ("<pre>\n  ```\n  a < b\n  ```\n</pre>\n", ["CodeSnippet   ```\n  a < b\n  ```"]),
        # -- a line that is indented four spaces more than the fence does not close it --
        (
            "  ```\n  x\n      ```\n  ```\n\n## T\n\n  ```\n  y\n  ```\n",
            ["CodeSnippet x\n    ```", "Title T", "CodeSnippet y"],
        ),
    ],
)
def test_partition_md_keeps_the_text_around_indented_code_fences(text: str, expected: list[str]):
    assert [f"{e.category} {e.text}" for e in partition_md(text=text)] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- raw HTML is not Markdown, so its entities and tags are read as such --
        (
            "<pre>\n  ```\n  &lt;b&gt;\n\n  <b>x</b>\n  ```\n</pre>\n",
            ["CodeSnippet   ```\n  <b>\n\n  x\n  ```"],
        ),
        (
            "<pre>\n<!-- </pre> -->\n  ```\n  x\n  ```\n</pre>\n",
            ["CodeSnippet \n  ```\n  x\n  ```"],
        ),
        # -- a tag in a comment does not affect the fences after it --
        ("<!-- <pre> -->\n\n- a\n  ```\n  x\n  ```\n", ["ListItem a", "CodeSnippet x"]),
        # -- a line below the fence does not make a heading of the list marker --
        ("1. ```\n   x\n   ```\n---\n", ["CodeSnippet x"]),
        ("1. ```\n   x\n   ```\n===\n", ["CodeSnippet x", "UncategorizedText ==="]),
    ],
)
def test_partition_md_indented_code_fences_next_to_html_and_rules(text: str, expected: list[str]):
    assert [f"{e.category} {e.text}" for e in partition_md(text=text)] == expected


def test_partition_md_keeps_an_example_fence_that_another_extension_renders():
    text = "a b\n\n    ```\n    x < y\n    ```\n"
    elements = partition_md(text=text, extensions=["fenced_code", "codehilite"])
    assert [e.text for e in elements] == ["a b", "```\nx < y\n```"]


@pytest.mark.parametrize("extension", ["extra", "markdown.extensions.fenced_code"])
def test_partition_md_reads_indented_code_fences_with_any_name_of_the_extension(extension: str):
    elements = partition_md(text="- a\n  ```\n  x\n  ```\n", extensions=[extension])
    assert [(e.category, e.text) for e in elements] == [
        (ElementType.LIST_ITEM, "a"),
        (ElementType.CODE_SNIPPET, "x"),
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
