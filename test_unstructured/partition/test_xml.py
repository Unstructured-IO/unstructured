"""Test-suite for `unstructured.partition.xml` module."""

from __future__ import annotations

import io
import tracemalloc
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Callable

import pytest
from lxml import etree
from pytest_mock import MockerFixture

from test_unstructured.unit_utils import example_doc_path
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import NarrativeText, Title
from unstructured.partition.auto import partition
from unstructured.partition.json import partition_json
from unstructured.partition.utils.constants import UNSTRUCTURED_INCLUDE_DEBUG_METADATA
from unstructured.partition.xml import _partition_events, get_leaf_elements, partition_xml
from unstructured.staging.base import elements_to_json


@pytest.mark.parametrize("source", ["filename", "file", "bytesio", "spooled"])
@pytest.mark.parametrize("xml_path", [None, "//item"])
@pytest.mark.parametrize(
    ("encoding", "byte_encoding", "text"),
    [
        ("windows-1252", "windows-1252", "Café crème"),
        ("windows-1251", "windows-1251", "Привет"),
        ("utf-8-sig", "utf-8", "Café 中文"),
        ("utf-8-sig", "utf-8-sig", "Café 中文"),
        ("utf_8_sig", "utf-8", "Café 中文"),
        ("utf_8_sig", "utf-8-sig", "Café 中文"),
    ],
)
def test_partition_xml_honors_explicit_encoding(
    tmp_path: Path, source: str, xml_path: str | None, encoding: str, byte_encoding: str, text: str
):
    data = f"<root><item>{text}</item></root>".encode(byte_encoding)
    path = tmp_path / "encoded.xml"
    path.write_bytes(data)

    with ExitStack() as stack:
        if source == "filename":
            kwargs = {"filename": str(path)}
        elif source == "file":
            kwargs = {"file": stack.enter_context(path.open("rb"))}
        elif source == "bytesio":
            kwargs = {"file": BytesIO(data)}
        else:
            stream = stack.enter_context(SpooledTemporaryFile(max_size=1))
            stream.write(data)
            stream.seek(0)
            kwargs = {"file": stream}

        elements = partition_xml(**kwargs, encoding=encoding, xml_path=xml_path, languages=["eng"])

        if "file" in kwargs:
            assert not kwargs["file"].closed
            kwargs["file"].seek(0)
            assert kwargs["file"].read() == data

    assert [element.text for element in elements] == [text]


@pytest.mark.parametrize("xml_path", [None, "//item"])
@pytest.mark.parametrize(
    ("encoding", "byte_encoding", "declaration"),
    [
        ("windows-1252", "windows-1252", "UTF-8"),
        ("utf-8-sig", "utf-8", "windows-1252"),
        ("utf-8-sig", "utf-8-sig", "windows-1252"),
        ("utf_8_sig", "utf-8", "windows-1252"),
        ("utf_8_sig", "utf-8-sig", "windows-1252"),
    ],
)
def test_partition_xml_explicit_encoding_overrides_declaration(
    encoding: str, byte_encoding: str, declaration: str, xml_path: str | None
):
    data = (f'<?xml version="1.0" encoding="{declaration}"?><root><item>Café</item></root>').encode(
        byte_encoding
    )

    stream = BytesIO(data)
    elements = partition_xml(file=stream, encoding=encoding, xml_path=xml_path, languages=["eng"])

    assert [element.text for element in elements] == ["Café"]
    assert not stream.closed


@pytest.mark.parametrize("xml_path", [None, "//item"])
def test_partition_xml_preserves_libxml2_encoding_names(xml_path: str | None):
    data = "<root><item>Café</item></root>".encode("utf-32-be")

    elements = partition_xml(
        file=BytesIO(data), encoding="UCS-4", xml_path=xml_path, languages=["eng"]
    )

    assert [element.text for element in elements] == ["Café"]


@pytest.mark.parametrize("xml_path", [None, "//item"])
def test_partition_xml_rejects_unknown_encoding_without_closing_stream(xml_path: str | None):
    stream = BytesIO(b"<root><item>Example</item></root>")

    with pytest.raises(LookupError, match="unknown encoding"):
        partition_xml(file=stream, encoding="not-an-encoding", xml_path=xml_path)

    assert not stream.closed


def test_partition_xml_detects_declared_encoding():
    data = '<?xml version="1.0" encoding="windows-1252"?><root><item>Café</item></root>'.encode(
        "windows-1252"
    )

    elements = partition_xml(file=BytesIO(data), languages=["eng"])

    assert [element.text for element in elements] == ["Café"]


def test_partition_xml_does_not_apply_byte_encoding_to_text():
    elements = partition_xml(
        text="<root><item>Café 中文</item></root>", encoding="windows-1252", languages=["eng"]
    )

    assert [element.text for element in elements] == ["Café 中文"]


@pytest.mark.parametrize(
    "declaration",
    ["ISO-8859-1", "windows-1252", "UTF-16", "UTF-32", "UTF-8"],
)
def test_partition_xml_text_ignores_a_conflicting_encoding_declaration(declaration: str):
    """An already-decoded `text` is Unicode. Its encoding declaration must not be reapplied.

    The text path encodes the string as UTF-8 for the parser. Trusting a declaration of
    ISO-8859-1 or windows-1252 then reads those UTF-8 bytes as Latin-1 (`café` -> `cafÃ©`).
    A UTF-16 or UTF-32 declaration does not match the UTF-8 bytes and used to raise
    XMLSyntaxError.
    """
    text = f'<?xml version="1.0" encoding="{declaration}"?><root><item>Café 中文</item></root>'

    elements = partition_xml(text=text, languages=["eng"])

    assert [element.text for element in elements] == ["Café 中文"]


def test_partition_xml_text_rewrites_the_declaration_without_an_encoding_override(
    mocker: MockerFixture,
):
    """The text path rewrites the declaration and does not tell the parser an encoding.

    Output tests can pass on newer libxml2 even if an encoding override is restored. Older
    libxml2 then drops or misreads the document, so the bytes and the parser argument both
    have to be checked.
    """
    seen: dict[str, object] = {}
    real_iterparse = etree.iterparse

    def capture(file: object, *args: object, **kwargs: object):
        seen["encoding"] = kwargs.get("encoding")
        seen["declaration"] = file.read(80)  # pyright: ignore[reportAttributeAccessIssue]
        file.seek(0)  # pyright: ignore[reportAttributeAccessIssue]
        return real_iterparse(file, *args, **kwargs)

    mocker.patch("unstructured.partition.xml.etree.iterparse", side_effect=capture)
    text = '<?xml version="1.0" encoding="ISO-8859-1"?><root><item>Café</item></root>'

    elements = partition_xml(text=text, languages=["eng"])

    assert [element.text for element in elements] == ["Café"]
    assert seen["encoding"] is None
    assert b'encoding="UTF-8"' in seen["declaration"]  # pyright: ignore[reportOperatorIssue]
    assert b"ISO-8859-1" not in seen["declaration"]  # pyright: ignore[reportOperatorIssue]


def test_partition_xml_text_keeps_a_declared_document_longer_than_32kb():
    """Rewriting the declaration has to cover the whole document, not only the first buffer.

    On older libxml2, telling the parser the bytes are UTF-8 while the declaration still
    says UTF-32 can succeed for about the first 32 KB and then drop the rest.
    """
    items = "".join(f"<item>Café 中文 {index}</item>" for index in range(3000))
    text = f'<?xml version="1.0" encoding="UTF-32"?><root>{items}</root>'
    assert len(text.encode("utf-8")) > 32 * 1024

    elements = partition_xml(text=text, languages=["eng"])

    assert len(elements) == 3000
    assert elements[0].text == "Café 中文 0"
    assert elements[-1].text == "Café 中文 2999"


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_filename(filename: str):
    file_path = example_doc_path(filename)
    elements = partition_xml(filename=file_path, xml_keep_tags=False)

    assert elements[0].text == "United States"
    assert elements[0].metadata.filename == filename
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"xml"}


def test_partition_xml_from_filename_with_metadata_filename():
    elements = partition_xml(
        example_doc_path("factbook.xml"), xml_keep_tags=False, metadata_filename="test"
    )

    assert elements[0].text == "United States"
    assert elements[0].metadata.filename == "test"


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_file(filename: str):
    file_path = example_doc_path(filename)
    with open(file_path, "rb") as f:
        elements = partition_xml(file=f, xml_keep_tags=False, metadata_filename=file_path)

    assert elements[0].text == "United States"
    assert elements[0].metadata.filename == filename


def test_partition_xml_from_file_with_metadata_filename():
    with open(example_doc_path("factbook.xml"), "rb") as f:
        elements = partition_xml(file=f, xml_keep_tags=False, metadata_filename="test")

    assert elements[0].text == "United States"
    assert elements[0].metadata.filename == "test"


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_file_rb(filename: str):
    file_path = example_doc_path(filename)
    with open(file_path, "rb") as f:
        elements = partition_xml(file=f, xml_keep_tags=False, metadata_filename=file_path)

    assert elements[0].text == "United States"
    assert elements[0].metadata.filename == filename


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_filename_with_tags_default_encoding(filename: str):
    file_path = example_doc_path(filename)
    elements = partition_xml(filename=file_path, xml_keep_tags=True)

    assert "<leader>Joe Biden</leader>" in elements[0].text
    assert elements[0].metadata.filename == filename


def test_partition_xml_from_text_with_tags():
    with open(example_doc_path("factbook.xml")) as f:
        text = f.read()
    elements = partition_xml(text=text, xml_keep_tags=True)

    assert "<leader>Joe Biden</leader>" in elements[0].text


def test_partition_xml_from_filename_with_tags_raises_encoding_error():
    with pytest.raises(UnicodeDecodeError):
        partition_xml(example_doc_path("factbook-utf-16.xml"), xml_keep_tags=True, encoding="utf-8")


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_file_with_tags_default_encoding(filename: str):
    file_path = example_doc_path(filename)
    with open(file_path, "rb") as f:
        elements = partition_xml(file=f, xml_keep_tags=True, metadata_filename=file_path)

    assert "<leader>Joe Biden</leader>" in elements[0].text
    assert elements[0].metadata.filename == filename


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_from_file_rb_with_tags_default_encoding(filename: str):
    file_path = example_doc_path(filename)
    with open(file_path, "rb") as f:
        elements = partition_xml(file=f, xml_keep_tags=True, metadata_filename=file_path)

    assert "<leader>Joe Biden</leader>" in elements[0].text
    assert elements[0].metadata.filename == filename


def test_partition_xml_from_file_rb_with_tags_raises_encoding_error():
    with pytest.raises(UnicodeDecodeError):
        with open(example_doc_path("factbook-utf-16.xml"), "rb") as f:
            partition_xml(
                file=f,
                xml_keep_tags=True,
                encoding="utf-8",
            )


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_xml_gets_the_XML_mime_type_in_metadata_filetype():
    XML_MIME_TYPE = "application/xml"
    elements = partition_xml(example_doc_path("factbook.xml"))
    assert all(e.metadata.filetype == XML_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{XML_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_xml_from_file_path_gets_last_modified_from_filesystem(mocker: MockerFixture):
    mocked_last_modification_date = "2029-07-05T09:24:28"

    mocker.patch(
        "unstructured.partition.xml.get_last_modified_date",
        return_value=mocked_last_modification_date,
    )

    elements = partition_xml(filename="example-docs/factbook.xml")

    assert elements[0].metadata.last_modified == mocked_last_modification_date


def test_partition_xml_from_file_gets_last_modified_None():
    with open("example-docs/factbook.xml", "rb") as f:
        elements = partition_xml(file=f)

    assert elements[0].metadata.last_modified is None


def test_partition_xml_from_file_path_prefers_metadata_last_modified(mocker: MockerFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    metadata_last_modified = "2020-07-05T09:24:28"

    mocker.patch(
        "unstructured.partition.xml.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_xml(
        filename="example-docs/factbook.xml",
        metadata_last_modified=metadata_last_modified,
    )

    assert elements[0].metadata.last_modified == metadata_last_modified


def test_partition_xml_from_file_prefers_metadata_last_modified():
    with open("example-docs/factbook.xml", "rb") as f:
        elements = partition_xml(file=f, metadata_last_modified="2029-07-05T09:24:28")

    assert elements[0].metadata.last_modified == "2029-07-05T09:24:28"


# ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["factbook.xml", "factbook-utf-16.xml"])
def test_partition_xml_with_json(filename: str):
    file_path = example_doc_path(filename)
    elements = partition_xml(filename=file_path, xml_keep_tags=False)
    test_elements = partition_json(text=elements_to_json(elements))

    assert len(elements) == len(test_elements)
    assert elements[0].metadata.page_number == test_elements[0].metadata.page_number
    assert elements[0].metadata.filename == test_elements[0].metadata.filename

    for i in range(len(elements)):
        assert elements[i] == test_elements[i]


def test_partition_xml_with_narrative_line_breaks():
    xml_text = """<xml>
        <parrot>
            <name>Conure</name>
            <description>A conure is a very friendly bird.
            Conures are feathery and like to dance.
            </description>
        </parrot>
    </xml>"""

    elements = partition_xml(text=xml_text)
    assert elements[0] == Title("Conure")
    assert isinstance(elements[1], NarrativeText)
    assert str(elements[1]).startswith("A conure is a very friendly bird.")
    assert str(elements[1]).strip().endswith("Conures are feathery and like to dance.")


@pytest.mark.parametrize("xml_path", [None, ".//body"])
def test_partition_xml_keeps_text_that_runs_through_child_elements(xml_path: str | None):
    xml_text = (
        "<doc><body><title>Report</title>"
        "<p>The <b>quick</b> brown <i>fox</i> jumps<!-- a comment --> over the dog.</p>"
        "<list><item>One</item><item>Two</item></list></body></doc>"
    )

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == [
        "Report",
        "The quick brown fox jumps over the dog.",
        "One",
        "Two",
    ]


@pytest.mark.parametrize("xml_path", [None, ".//body"])
@pytest.mark.parametrize(
    ("body", "expected_texts"),
    [
        # -- a record of fields keeps its fields apart, and so does the prose around it --
        (
            "<body>Inventory:<record><name>Alice</name><price>12</price></record>"
            "<record><name>Bob</name><price>34</price></record>Total: 46</body>",
            ["Inventory:", "Alice", "12", "Bob", "34", "Total: 46"],
        ),
        # -- so does a list --
        (
            "<body>Steps:<list><item>Install</item><item>Run</item></list>then check the logs."
            "</body>",
            ["Steps:", "Install", "Run", "then check the logs."],
        ),
        # -- an inline element that wraps another one is still part of the sentence --
        (
            "<body>See <link><label>the docs</label></link> for <b>more</b>.</body>",
            ["See the docs for more."],
        ),
    ],
)
def test_partition_xml_keeps_structural_children_of_prose_apart(
    body: str, expected_texts: list[str], xml_path: str | None
):
    elements = partition_xml(text=f"<doc>{body}</doc>", xml_path=xml_path)

    assert [e.text for e in elements] == expected_texts


def test_partition_xml_reads_a_wrapper_as_the_text_it_wraps():
    # -- the indentation around a lone child is not part of its text --
    xml_text = (
        "<doc>\n  <paragraph>\n    <content>Text one.</content>\n  </paragraph>\n"
        "  <paragraph>\n    <content>Text two.</content>\n  </paragraph>\n</doc>"
    )

    assert list(get_leaf_elements(None, None, xml_text, None)) == ["Text one.", "Text two."]


@pytest.mark.parametrize(
    ("xml_text", "xml_path", "expected_texts"),
    [
        (
            "<doc><section><p>Alpha.</p><p>Beta.</p></section></doc>",
            ".//section | .//p",
            ["Alpha.", "Beta."],
        ),
        ("<doc><section><p>Alpha.</p><p>Beta.</p></section></doc>", ".//*", ["Alpha.", "Beta."]),
        # -- distinct elements with the same text are both kept --
        ("<doc><p>Same.</p><p>Same.</p></doc>", ".//p", ["Same.", "Same."]),
        # -- a comment or processing instruction ahead of the root is not the context node --
        ('<?xml-stylesheet href="s.xsl"?><!-- head --><doc><p>One.</p></doc>', ".//p", ["One."]),
    ],
)
def test_partition_xml_reads_overlapping_xpath_matches_once(
    xml_text: str, xml_path: str, expected_texts: list[str]
):
    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == expected_texts


@pytest.mark.parametrize("xml_path", [None, ".//p"])
def test_partition_xml_keeps_the_text_around_a_comment_or_processing_instruction(
    xml_path: str | None,
):
    xml_text = "<root><p>alpha <!-- a note -->beta</p><p>gamma <?php echo 1; ?>delta</p></root>"

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == ["alpha beta", "gamma delta"]


_ENTITY_DOCTYPE = '<!DOCTYPE doc [<!ENTITY product "Acme"><!ENTITY version "4.2">]>'


@pytest.mark.parametrize("xml_path", [None, ".//p"])
@pytest.mark.parametrize(
    ("content", "expected_text"),
    [
        ("Install &product; on each host.", "Install &product; on each host."),
        ("&product; runs on each host.", "&product; runs on each host."),
        ("Install &product; &version; now", "Install &product; &version; now"),
        ("&product;&version;", "&product;&version;"),
        ("Run <b>the &product; tool</b> now.", "Run the &product; tool now."),
        ("Run <b>it</b> with &product; now.", "Run it with &product; now."),
        ("Run &product; <b>twice</b>.", "Run &product; twice."),
        ("Run <!-- c -->&product; now.", "Run &product; now."),
    ],
)
def test_partition_xml_keeps_the_text_around_an_entity_reference(
    content: str, expected_text: str, xml_path: str | None
):
    xml_text = f"{_ENTITY_DOCTYPE}<doc><p>{content}</p><p>Second.</p></doc>"

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == [expected_text, "Second."]


def test_partition_xml_keeps_the_text_after_an_entity_from_an_external_dtd():
    xml_text = (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"'
        ' "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
        "<html><body><p>Open from 9&nbsp;am to 5&nbsp;pm on weekdays.</p></body></html>"
    )

    elements = partition_xml(text=xml_text)

    assert [e.text for e in elements] == ["Open from 9&nbsp;am to 5&nbsp;pm on weekdays."]


@pytest.mark.parametrize("xml_path", [None, "."])
@pytest.mark.parametrize(
    ("content", "expected_texts"),
    [
        ("<p>One.</p>&product;<p>Two.</p>", ["One.", "&product;", "Two."]),
        ("<p>One.</p>\n&product;\n<p>Two.</p>", ["One.", "&product;", "Two."]),
        ("&product;<p>One.</p><p>Two.</p>&version;", ["&product;", "One.", "Two.", "&version;"]),
        (
            "<r><n>x</n><v>1</v></r>&product;<r><n>y</n><v>2</v></r>",
            ["x", "1", "&product;", "y", "2"],
        ),
        # -- text between blocks joins them, whether or not it holds a reference --
        ("<p>One.</p>&product; note<p>Two.</p>", ["One.&product; noteTwo."]),
        # -- a reference does not make a container of an element with a single child --
        ("<s><p>One.</p>&product;</s><s><p>Two.</p></s>", ["One.&product;", "Two."]),
    ],
)
def test_partition_xml_keeps_blocks_apart_around_an_entity_reference(
    content: str, expected_texts: list[str], xml_path: str | None
):
    xml_text = f"{_ENTITY_DOCTYPE}<doc>{content}</doc>"

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == expected_texts


_SENTENCES_WITH_A_REFERENCE_NEXT_TO_AN_INLINE_ELEMENT = [
    ("Total: <span><b>5</b>&product;</span> items.", "Total: 5&product; items."),
    ("Total: <span>&product;<b>5</b></span> items.", "Total: &product;5 items."),
    ("See <a><em>the guide</em>&product;</a> for <i>more</i>.", "See the guide&product; for more."),
    ("<b>Run</b> &product;", "Run &product;"),
    ("&product; <b>Run</b>", "&product; Run"),
]


@pytest.mark.parametrize("xml_path", [None, "."])
@pytest.mark.parametrize(
    ("content", "expected_text"), _SENTENCES_WITH_A_REFERENCE_NEXT_TO_AN_INLINE_ELEMENT
)
def test_partition_xml_keeps_a_sentence_whole_when_a_reference_is_next_to_an_inline_element(
    content: str, expected_text: str, xml_path: str | None
):
    xml_text = f"{_ENTITY_DOCTYPE}<doc><p>{content}</p><p>Second.</p></doc>"

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == [expected_text, "Second."]


_XHTML_DOCTYPE = (
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"'
    ' "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
)

_CONTENT_WITH_A_SPACE_ENTITY = [
    # -- alone in an element next to another inline element, inside a sentence --
    ("<p>Total: <span><b>5</b><i>&nbsp;</i></span> items.</p>", ["Total: 5&nbsp; items."]),
    ("<p>Total: <span><i>&nbsp;</i><b>5</b></span> items.</p>", ["Total: &nbsp;5 items."]),
    ("<p>Total: <span><b>5</b>&nbsp;</span> items.</p>", ["Total: 5&nbsp; items."]),
    # -- alone between blocks, or in a block of its own --
    ("<p>One.</p>&nbsp;<p>Two.</p>", ["One.", "Two."]),
    ("<p>One.</p><p>&nbsp;</p><p>Two.</p>", ["One.", "Two."]),
    ("<table><tr><td>A</td><td>&nbsp;</td><td>B</td></tr></table>", ["A", "B"]),
    # -- next to a reference that is content --
    ("<p>&copy;&nbsp;&reg;</p><p>Two.</p>", ["&copy;&nbsp;&reg;", "Two."]),
    # -- the other space entities of XHTML --
    ("<p>One.</p>&ensp;<p>Two.</p>&emsp;<p>Three.</p>&thinsp;", ["One.", "Two.", "Three."]),
    # -- a long run of them, which must not use up the limit on pending pieces --
    pytest.param(
        "<p>Total: <span>" + "&nbsp;" * 500 + "<b>5</b></span> items.</p>",
        ["Total: " + "&nbsp;" * 500 + "5 items."],
        id="long-run",
    ),
    pytest.param(
        "<p>Total: <span>" + "&nbsp; " * 500 + "<b>5</b></span> items.</p>",
        ["Total: " + "&nbsp; " * 500 + "5 items."],
        id="long-run-with-whitespace",
    ),
]


@pytest.mark.parametrize("xml_path", [None, "."])
@pytest.mark.parametrize(("content", "expected_texts"), _CONTENT_WITH_A_SPACE_ENTITY)
def test_partition_xml_does_not_count_a_space_entity_as_content(
    content: str, expected_texts: list[str], xml_path: str | None
):
    xml_text = f"{_XHTML_DOCTYPE}<html><body>{content}</body></html>"

    elements = partition_xml(text=xml_text, xml_path=xml_path)

    assert [e.text for e in elements] == expected_texts


class _TrickleFile(io.RawIOBase):
    """A file whose reads return at most `size` bytes, so text is split across parser reads."""

    def __init__(self, data: bytes, size: int):
        self._data, self._position, self._size = data, 0, size
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        size = self._size if size is None or size < 0 else min(size, self._size)
        chunk = self._data[self._position : self._position + size]
        self._position += len(chunk)
        self.bytes_read += len(chunk)
        return chunk


@pytest.mark.parametrize("read_size", [1, 2, 3, 7])
def test_partition_xml_does_not_depend_on_where_the_parser_reads_end(read_size: int):
    xml = (
        "<doc><body>Intro <b>bold</b> and caf&#233; &amp; more.<record><name>Alice</name>"
        "<price>12</price></record><!-- c -->tail text<?pi x?> end.</body></doc>"
    ).encode()

    texts = list(get_leaf_elements(None, _TrickleFile(xml, read_size), None, None))

    assert texts == ["Intro bold and café & more.", "Alice", "12", "tail text end."]


@pytest.mark.parametrize("read_size", [1, 2, 3, 7])
def test_partition_xml_reads_entity_references_wherever_the_parser_reads_end(read_size: int):
    xml = (
        f"{_ENTITY_DOCTYPE}<doc>&product; intro<record><name>Alice &version; B</name>"
        "<price>12</price></record>&product; between &version;<record><name>Bob</name>"
        "<price>&version;</price></record> end &product;</doc>"
    ).encode()

    texts = list(get_leaf_elements(None, _TrickleFile(xml, read_size), None, None))

    assert texts == [
        "&product; intro",
        "Alice &version; B",
        "12",
        "&product; between &version;",
        "Bob",
        "&version;",
        " end &product;",
    ]


@pytest.mark.parametrize("read_size", [1, 2, 3, 7])
def test_partition_xml_keeps_blocks_apart_wherever_the_parser_reads_end(read_size: int):
    xml = (
        f"{_ENTITY_DOCTYPE}<doc><p>One.</p>&product;<p>Two.</p>"
        "<r><n>x</n><v>1</v></r>&version;<r><n>y</n><v>2</v></r></doc>"
    ).encode()

    texts = list(get_leaf_elements(None, _TrickleFile(xml, read_size), None, None))

    assert texts == ["One.", "&product;", "Two.", "x", "1", "&version;", "y", "2"]


@pytest.mark.parametrize("read_size", [1, 2, 3, 7])
@pytest.mark.parametrize(
    ("content", "expected_text"), _SENTENCES_WITH_A_REFERENCE_NEXT_TO_AN_INLINE_ELEMENT
)
def test_partition_xml_keeps_a_sentence_whole_wherever_the_parser_reads_end(
    content: str, expected_text: str, read_size: int
):
    xml = f"{_ENTITY_DOCTYPE}<doc><p>{content}</p><p>Second.</p></doc>".encode()

    texts = list(get_leaf_elements(None, _TrickleFile(xml, read_size), None, None))

    assert texts == [expected_text, "Second."]


@pytest.mark.parametrize("read_size", [1, 2, 3, 7])
@pytest.mark.parametrize(("content", "expected_texts"), _CONTENT_WITH_A_SPACE_ENTITY)
def test_partition_xml_does_not_count_a_space_entity_wherever_the_parser_reads_end(
    content: str, expected_texts: list[str], read_size: int
):
    xml = f"{_XHTML_DOCTYPE}<html><body>{content}</body></html>".encode()

    texts = list(get_leaf_elements(None, _TrickleFile(xml, read_size), None, None))

    assert texts == expected_texts


def test_partition_xml_does_not_join_many_blocks_because_of_an_entity_reference():
    paragraphs = "<p>Some text.</p>" * 1500
    xml_text = f"{_ENTITY_DOCTYPE}<doc>{paragraphs}&product;{paragraphs}</doc>"

    elements = partition_xml(text=xml_text)

    assert [e.text for e in elements] == [
        *["Some text."] * 1500,
        "&product;",
        *["Some text."] * 1500,
    ]


def _whitespace_records(count: int) -> bytes:
    return ("<root>" + "<record>   </record>\n" * count + "</root>").encode()


def _records(count: int) -> bytes:
    record = "<record><name>Alice</name><price>12</price></record>\n"
    return ("<root>" + record * count + "</root>").encode()


def _nested_records(depth: int) -> bytes:
    level = "<section>" + "<record><name>Alice</name><price>12</price></record>" * 50
    return (level * depth + "</section>" * depth).encode()


def _blank_sections(count: int) -> bytes:
    # -- blank records nested in sections: no text is emitted, and none may be kept --
    section = "<section>" + "<record> </record>" * 500 + "</section>"
    return ("<root>" + section * count + "</root>").encode()


def _comments(count: int) -> bytes:
    return ("<root>" + "<!-- c -->   \n<?pi x?>\n" * count + "</root>").encode()


# -- 100 blank elements stay below the piece limit; it is the size of their whitespace that grows --
def _wide_whitespace_records(width: int) -> bytes:
    return ("<root>" + ("<record>" + " " * width + "</record>") * 100 + "</root>").encode()


def _wide_blank_sections(width: int) -> bytes:
    section = "<section>" + ("<record>" + " " * width + "</record>") * 10 + "</section>"
    return ("<root>" + section * 10 + "</root>").encode()


def _wide_comment_tails(width: int) -> bytes:
    return ("<root>" + ("<!-- c -->" + " " * width + "<?pi x?>") * 50 + "</root>").encode()


def _peak_memory_while_partitioning(xml: bytes) -> int:
    tracemalloc.start()
    try:
        for _ in get_leaf_elements(None, io.BytesIO(xml), None, None):
            pass
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    ("make_xml", "small", "large"),
    [
        (_whitespace_records, 10_000, 100_000),
        (_records, 10_000, 100_000),
        (_nested_records, 20, 200),
        (_blank_sections, 20, 200),
        (_comments, 10_000, 100_000),
        (_wide_whitespace_records, 16_384, 163_840),
        (_wide_blank_sections, 16_384, 163_840),
        (_wide_comment_tails, 16_384, 163_840),
    ],
)
def test_partition_xml_keeps_pending_text_bounded(
    make_xml: Callable[[int], bytes], small: int, large: int
):
    # -- text that is final is emitted, not kept until the root closes, so ten times the input
    # -- does not take ten times the memory --
    small_peak = _peak_memory_while_partitioning(make_xml(small))
    large_peak = _peak_memory_while_partitioning(make_xml(large))

    assert large_peak < 2 * small_peak


_BETWEEN_RECORDS = (
    "<root><record><a>A</a><b>B</b></record>BETWEEN"
    "<wrapper><record><a>C</a><b>D</b></record></wrapper>{after}</root>"
)


@pytest.mark.parametrize(
    ("after", "expected_texts"),
    [("", ["A", "B", "BETWEEN", "C", "D"]), ("AFTER", ["A", "B", "BETWEEN", "C", "D", "AFTER"])],
)
@pytest.mark.parametrize("read_size", [None, 1, 3, 7])
def test_partition_xml_keeps_text_between_records_in_document_order(
    after: str, expected_texts: list[str], read_size: int | None
):
    xml = _BETWEEN_RECORDS.format(after=after).encode()
    file = io.BytesIO(xml) if read_size is None else _TrickleFile(xml, read_size)

    assert list(get_leaf_elements(None, file, None, None)) == expected_texts
    assert [e.text for e in partition_xml(text=xml.decode(), xml_path=".")] == expected_texts


def test_partition_xml_releases_a_tail_it_has_read_before_the_parent_ends():
    tail = " " * 1000 + "BETWEEN"
    xml = f"<root><record><a>A</a><b>B</b></record>{tail}<record><a>C</a><b>D</b></record></root>"
    records: list[etree._Element] = []  # pyright: ignore[reportPrivateUsage]

    def events():
        events = ("start", "end", "comment", "pi")
        for event, node in etree.iterparse(_TrickleFile(xml.encode(), 7), events=events):
            if event == "end" and node.tag == "record":
                records.append(node)
            yield event, node

    texts = _partition_events(events(), clear=True)

    assert [next(texts) for _ in range(3)] == ["A", "B", tail]
    # -- the root is still open, and the record keeps no copy of the text it handed over --
    assert records[0].tail is None
    assert list(texts) == ["C", "D"]


def test_partition_xml_leaves_the_tree_unchanged_when_it_does_not_clear_it():
    root = etree.fromstring("<root><record><a>A</a><b>B</b></record>BETWEEN<record/></root>")

    events = etree.iterwalk(root, events=("start", "end", "comment", "pi"))
    assert list(_partition_events(events, clear=False)) == ["A", "B", "BETWEEN"]
    assert root[0].tail == "BETWEEN"


def test_partition_xml_streams_the_texts_of_a_large_file():
    xml = _records(100_000)
    file = _TrickleFile(xml, 64 * 1024)

    first_text = next(get_leaf_elements(None, file, None, None))

    assert first_text == "Alice"
    assert file.bytes_read < len(xml) // 10


def test_add_chunking_strategy_on_partition_xml():
    file_path = example_doc_path("factbook.xml")
    elements = partition_xml(file_path)
    chunk_elements = partition_xml(file_path, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)
    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_xml_element_metadata_has_languages():
    file_path = example_doc_path("factbook.xml")
    elements = partition_xml(file_path)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_xml_respects_detect_language_per_element():
    elements = partition_xml(
        example_doc_path("language-docs/eng_spa_mult.xml"), detect_language_per_element=True
    )
    langs = [element.metadata.languages for element in elements]
    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]


@pytest.mark.parametrize("source", ["filename", "file", "spooled"])
@pytest.mark.parametrize("xml_path", [None, "//leaf"])
@pytest.mark.parametrize("encoding", [None, "utf-16"])
def test_partition_xml_from_an_empty_document_produces_no_elements(
    tmp_path: Path, source: str, xml_path: str | None, encoding: str | None
):
    file_path = tmp_path / "empty.xml"
    file_path.write_bytes(b"")

    with ExitStack() as stack:
        if source == "filename":
            kwargs = {"filename": str(file_path)}
        elif source == "file":
            kwargs = {"file": BytesIO()}
        else:
            kwargs = {"file": stack.enter_context(SpooledTemporaryFile())}

        assert partition_xml(**kwargs, xml_path=xml_path, encoding=encoding) == []


@pytest.mark.parametrize(
    "content",
    [
        b" \n",
        b"not xml",
        b"<a>",
        # -- lxml reports these two with the same message as an empty document --
        b"<r>&x;</r>",
        b"<r>" + b"<p>kept</p>" * 1200 + b"&x;</r>",
    ],
    ids=["whitespace", "text", "unclosed", "undeclared-entity", "late-undeclared-entity"],
)
def test_partition_xml_still_raises_on_a_document_that_is_not_empty(tmp_path: Path, content: bytes):
    file_path = tmp_path / "bad.xml"
    file_path.write_bytes(content)

    with pytest.raises(etree.XMLSyntaxError):
        partition_xml(filename=str(file_path))
    with pytest.raises(etree.XMLSyntaxError):
        partition_xml(file=BytesIO(content))


def test_partition_xml_keeps_the_error_after_elements_even_if_the_source_reports_empty(
    mocker: MockerFixture,
):
    mocker.patch("unstructured.partition.xml._is_empty", return_value=True)
    content = b"<r>" + b"<p>kept</p>" * 1200 + b"&x;</r>"

    with pytest.raises(etree.XMLSyntaxError):
        partition_xml(file=BytesIO(content))


def test_partition_xml_keeps_the_error_if_the_file_is_emptied_while_parsing(
    tmp_path: Path, mocker: MockerFixture
):
    file_path = tmp_path / "bad.xml"
    file_path.write_bytes(b"<r>&x;</r>")

    def emptied_while_parsing(**kwargs):
        try:
            yield from get_leaf_elements(**kwargs)
        finally:
            file_path.write_bytes(b"")

    mocker.patch("unstructured.partition.xml.get_leaf_elements", emptied_while_parsing)

    with pytest.raises(etree.XMLSyntaxError):
        partition_xml(filename=str(file_path))


def test_partition_of_an_empty_stream_with_an_xml_content_type_produces_no_elements():
    assert partition(file=BytesIO(), content_type="application/xml") == []


@pytest.mark.parametrize(
    "xml_path", ["//b/text()", "//b/@name", "string(//b)", "count(//b)", "boolean(//b)"]
)
def test_partition_xml_rejects_xpath_that_does_not_select_elements(xml_path: str):
    with pytest.raises(ValueError, match="xml_path must select elements"):
        partition_xml(text='<a><b name="alpha">First one.</b></a>', xml_path=xml_path)
