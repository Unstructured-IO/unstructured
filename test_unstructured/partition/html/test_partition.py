# pyright: reportPrivateUsage=false

"""Test suite for `unstructured.partition.html.partition` module."""

from __future__ import annotations

import io
import os
import pathlib
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Optional

import pytest
from bs4 import BeautifulSoup
from lxml import etree

from test_unstructured.unit_utils import (
    FixtureRequest,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    example_doc_text,
    function_mock,
    http_response,
)
from unstructured.chunking.dispatch import reconstruct_table_from_chunks
from unstructured.chunking.title import chunk_by_title
from unstructured.cleaners.core import clean_extra_whitespace
from unstructured.documents.elements import (
    Address,
    CodeSnippet,
    CompositeElement,
    Element,
    ElementType,
    FigureCaption,
    Image,
    ListItem,
    NarrativeText,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.file_utils.encoding import read_txt_file
from unstructured.partition.html import parser as parser_module
from unstructured.partition.html import partition_html
from unstructured.partition.html.convert import elements_to_html
from unstructured.partition.html.partition import HtmlPartitionerOptions, _HtmlPartitioner

# ================================================================================================
# SOURCE HTML LOADING BEHAVIORS
# ================================================================================================

# -- document-source (filename, file, text, url) -------------------------------------------------


def test_partition_html_accepts_a_file_path(tmp_path: pathlib.Path):
    file_path = str(tmp_path / "sample-doc.html")
    with open(file_path, "w") as f:
        f.write(
            "<html>\n"
            "  <body>\n"
            "    <h1>A Great and Glorious Section</h1>\n"
            "    <p>Dear Leader is the best. He is such a wonderful engineer!</p>\n"
            "    <p></p>\n"
            "    <p>Another Magnificent paragraph</p>\n"
            "    <p><b>The prior element is a title based on its capitalization patterns!</b></p>\n"
            "    <table>\n"
            "      <tbody>\n"
            "        <tr>\n"
            "          <td><p>I'm in a table</p></td>\n"
            "        </tr>\n"
            "      </tbody>\n"
            "    </table>\n"
            "    <h2>A New Beginning</h2>\n"
            "    <div>Here is the start of a new page.</div>\n"
            "  </body>\n"
            "</html>\n"
        )

    elements = partition_html(file_path)

    assert len(elements) == 7
    assert elements == [
        Title("A Great and Glorious Section"),
        NarrativeText("Dear Leader is the best. He is such a wonderful engineer!"),
        Text("Another Magnificent paragraph"),
        NarrativeText("The prior element is a title based on its capitalization patterns!"),
        Table("I'm in a table"),
        Title("A New Beginning"),
        NarrativeText("Here is the start of a new page."),
    ]
    assert all(e.metadata.filename == "sample-doc.html" for e in elements)


def test_user_without_file_write_permission_can_partition_html(tmp_path: pathlib.Path):
    read_only_file_path = tmp_path / "example-10k-readonly.html"
    read_only_file_path.write_text(example_doc_text("example-10k-1p.html"))
    read_only_file_path.chmod(0o444)

    elements = partition_html(filename=str(read_only_file_path.resolve()))

    assert len(elements) > 0


def test_partition_html_accepts_a_file_like_object():
    with open(example_doc_path("example-10k-1p.html"), "rb") as f:
        elements = partition_html(file=f)

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("newline", [None, ""])
@pytest.mark.parametrize("mode", ["r", "r+"])
@pytest.mark.parametrize(
    "padding", ["", "<!--" + "café ☕ " * 2000 + "-->\r\n"], ids=["short", "beyond-buffer"]
)
def test_partition_html_preserves_a_partially_iterated_text_handle(
    encoding: str, newline: str | None, mode: str, padding: str, tmp_path: pathlib.Path
):
    html = (
        "<!DOCTYPE html>\r\n"
        "<html><body>\r\n"
        f"{padding}"
        "<h1>Original café document</h1>\r\n"
        "<p>The original document remains readable after partitioning.</p>\r\n"
        "</body></html>\r\n"
    )
    path = tmp_path / "document.html"
    path.write_bytes(html.encode(encoding))
    with path.open(mode, encoding=encoding, newline=newline) as stream:
        first_line = next(stream)
        with pytest.raises(OSError, match="telling position disabled"):
            stream.tell()

        elements = partition_html(file=stream, languages=["eng"])

        assert [element.text for element in elements] == [
            "Original café document",
            "The original document remains readable after partitioning.",
        ]
        assert not stream.closed
        remaining = html.replace("\r\n", "\n") if newline is None else html
        assert first_line + next(stream) + stream.read() == remaining


def test_partition_html_accepts_an_html_str():
    elements = partition_html(text=example_doc_text("example-10k-1p.html"))
    assert len(elements) > 0


def test_partition_html_keeps_body_content_when_main_is_empty():
    """An empty <main> must not hide the rest of the document."""
    html = "<html><body><main></main><p>Important body text remains.</p></body></html>"

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Important body text remains."]


def test_partition_html_keeps_body_content_when_main_has_only_stripped_tags():
    html = (
        "<html><body><main><script>ignored()</script></main>"
        "<p>Visible paragraph after an empty main.</p></body></html>"
    )

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Visible paragraph after an empty main."]


def test_partition_html_keeps_body_content_when_main_has_only_nav():
    html = (
        "<html><body><main><nav>Home About</nav></main>"
        "<p>Body text beside a nav-only main.</p></body></html>"
    )

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Body text beside a nav-only main."]


def test_partition_html_still_prefers_a_main_that_has_content():
    html = (
        "<html><body><main><p>Inside the main region.</p></main>"
        "<p>Outside the main region.</p></body></html>"
    )

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Inside the main region."]


@pytest.mark.parametrize(
    ("setting", "enabled"),
    [(None, False), ("0", False), ("other", False), ("1", True), ("TRUE", True), ("yes", True)],
)
def test_partition_html_selects_parser_limits(monkeypatch, setting, enabled):
    if setting is None:
        monkeypatch.delenv("UNSTRUCTURED_HTML_HUGE_TREE", raising=False)
    else:
        monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", setting)
    constructor = Mock(wraps=etree.HTMLParser)
    monkeypatch.setattr(parser_module.etree, "HTMLParser", constructor)

    elements = partition_html(text="<h1>Report<!--hidden--><?note hidden?></h1>")

    constructor.assert_called_once_with(remove_comments=True, remove_pis=True, huge_tree=enabled)
    assert elements == [Title("Report")]


@pytest.fixture
def deeply_nested_html():
    """The contributor's fixed document from #4340."""
    depth = 260
    return (
        "<html><body>"
        + "<div>" * depth
        + "<p>deeply nested paragraph</p>"
        + "</div>" * depth
        + "</body></html>"
    )


def test_partition_html_parses_deeply_nested_html_when_huge_tree_enabled(
    monkeypatch, deeply_nested_html
):
    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", "1")
    assert [e.text for e in partition_html(text=deeply_nested_html)] == ["deeply nested paragraph"]


def test_partition_html_preserves_paragraph_or_warns(monkeypatch, caplog, deeply_nested_html):
    monkeypatch.delenv("UNSTRUCTURED_HTML_HUGE_TREE", raising=False)
    texts = [e.text for e in partition_html(text=deeply_nested_html)]
    if not texts:
        assert "Extracted content may be incomplete" in caplog.text
    else:
        assert texts == ["deeply nested paragraph"]


@pytest.mark.parametrize("setting", ["0", "1"])
def test_partition_html_warns_when_parser_reports_depth_truncation(monkeypatch, caplog, setting):
    class ParserWithDepthDiagnostic(etree.HTMLParser):
        @property
        def error_log(self):
            return [Mock(message="Excessive depth in document: 256, use XML_PARSE_HUGE option")]

    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", setting)
    monkeypatch.setattr(parser_module.etree, "HTMLParser", ParserWithDepthDiagnostic)

    elements = partition_html(text="<h1>Surviving title</h1>")

    assert elements == [Title("Surviving title")]
    assert "Extracted content may be incomplete" in caplog.text
    assert ("UNSTRUCTURED_HTML_HUGE_TREE=1" in caplog.text) == (setting == "0")


@pytest.mark.parametrize("html", ["<p>Report</p>", "<main><p>Report</p></main>"])
def test_partition_html_explains_traversal_recursion_errors(monkeypatch, html: str):
    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", "1")
    monkeypatch.setattr(parser_module.Flow, "iter_elements", Mock(side_effect=RecursionError))
    with pytest.raises(RecursionError) as exc:
        partition_html(text=html)
    assert "Check nesting depth" in exc.value.__notes__[0]


@pytest.mark.parametrize("html", ["<body></body>", "<body><!-- comment --></body>", "<p></div>"])
def test_partition_html_empty_output_without_depth_diagnostic_is_quiet(monkeypatch, caplog, html):
    monkeypatch.delenv("UNSTRUCTURED_HTML_HUGE_TREE", raising=False)
    assert partition_html(text=html) == []
    assert "UNSTRUCTURED_HTML_HUGE_TREE" not in caplog.text


def test_partition_html_accepts_a_url_to_an_HTML_document(safe_get_: Mock):
    safe_get_.return_value = FakeResponse(
        text=example_doc_text("example-10k-1p.html"),
        status_code=200,
        headers={"Content-Type": "text/html"},
    )

    elements = partition_html(url="https://fake.url")

    safe_get_.assert_called_once_with("https://fake.url", headers={}, verify=True)
    assert len(elements) > 0


def test_partition_html_raises_when_no_path_or_file_or_text_or_url_is_specified():
    with pytest.raises(ValueError, match="Exactly one of filename, file, text, or url must be sp"):
        partition_html()


# -- encoding for filename, file, and text -------------------------------------------------------


@pytest.mark.parametrize(
    "filename", ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html"]
)
def test_partition_html_from_filename_raises_when_explicit_encoding_is_wrong(filename: str):
    with pytest.raises(UnicodeDecodeError):
        with open(example_doc_path(filename), "rb") as f:
            partition_html(file=f, encoding="utf-8")


@pytest.mark.parametrize(
    "filename",
    ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html", "fake-html-lang-de.html"],
)
def test_partition_html_from_filename_default_encoding(filename: str):
    elements = partition_html(example_doc_path(filename))

    assert len(elements) > 0
    assert all(e.metadata.filename == filename for e in elements)
    if filename == "fake-html-lang-de.html":
        assert elements == EXPECTED_OUTPUT_LANGUAGE_DE


@pytest.mark.parametrize(
    "filename", ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html"]
)
def test_partition_html_from_file_raises_encoding_error(filename: str):
    with open(example_doc_path(filename), "rb") as f:
        file = io.BytesIO(f.read())

    with pytest.raises(UnicodeDecodeError, match="'utf-8' codec can't decode byte 0xff in posi"):
        partition_html(file=file, encoding="utf-8")


@pytest.mark.parametrize(
    "filename",
    ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html", "fake-html-lang-de.html"],
)
def test_partition_html_from_file_default_encoding(filename: str):
    with open(example_doc_path(filename), "rb") as f:
        elements = partition_html(file=f)

    assert len(elements) > 0
    if filename == "fake-html-lang-de.html":
        assert elements == EXPECTED_OUTPUT_LANGUAGE_DE


@pytest.mark.parametrize(
    "filename", ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html"]
)
def test_partition_html_from_file_rb_raises_encoding_error(filename: str):
    with pytest.raises(UnicodeDecodeError, match="'utf-8' codec can't decode byte 0xff in posi"):
        with open(example_doc_path(filename), "rb") as f:
            partition_html(file=f, encoding="utf-8")


@pytest.mark.parametrize(
    "filename",
    ["example-10k-utf-16.html", "example-steelJIS-datasheet-utf-16.html", "fake-html-lang-de.html"],
)
def test_partition_html_from_file_rb_default_encoding(filename: str):
    with open(example_doc_path(filename), "rb") as f:
        elements = partition_html(file=f)

    assert len(elements) > 0
    if filename == "fake-html-lang-de.html":
        assert elements == EXPECTED_OUTPUT_LANGUAGE_DE


def test_partition_html_processes_chinese_chracters():
    html_text = "<html><div><p>每日新闻</p></div></html>"
    elements = partition_html(text=html_text)
    assert elements[0].text == "每日新闻"


def test_emoji_appears_with_emoji_utf8_code():
    assert partition_html(text='<html charset="utf-8"><p>Hello &#128512;</p></html>') == [
        Text("Hello 😀")
    ]


# -- partition_html() from URL -------------------------------------------------------------------


def test_partition_html_from_url_raises_on_failure_response_status_code(safe_get_: Mock):
    safe_get_.return_value = FakeResponse(
        text=example_doc_text("example-10k-1p.html"),
        status_code=500,
        headers={"Content-Type": "text/html"},
    )

    with pytest.raises(ValueError, match="Error status code on GET of provided URL: 500"):
        partition_html(url="https://fake.url")


def test_partition_html_from_url_raises_on_response_of_wrong_content_type(safe_get_: Mock):
    safe_get_.return_value = FakeResponse(
        text=example_doc_text("example-10k-1p.html"),
        status_code=200,
        headers={"Content-Type": "application/json"},
    )

    with pytest.raises(ValueError, match="Expected content type text/html. Got application/json."):
        partition_html(url="https://fake.url")


def test_partition_from_url_includes_provided_headers_in_request(safe_get_: Mock):
    safe_get_.return_value = FakeResponse(
        text="<html><head></head><body><p>What do I know? Who needs to know it?</p></body></html>",
        status_code=200,
        headers={"Content-Type": "text/html"},
    )

    partition_html(url="https://example.com", headers={"User-Agent": "test"})

    safe_get_.assert_called_once_with(
        "https://example.com", headers={"User-Agent": "test"}, verify=True
    )


def test_partition_html_from_url_reads_a_UTF_8_page_that_declares_no_charset(safe_get_: Mock):
    # -- `requests` decodes a `text/*` response without a charset as ISO-8859-1 --
    text = "It’s a naïve “quote” — 中文 … résumé"
    safe_get_.return_value = http_response(
        f"<h1>Café menü</h1><p>{text}</p>".encode("utf-8"), "text/html"
    )

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == ["Café menü", text]


def test_partition_html_from_url_decodes_with_an_explicit_encoding(safe_get_: Mock):
    text = "It’s a naïve “quote” — résumé…"
    safe_get_.return_value = http_response(f"<p>{text}</p>".encode("cp1252"), "text/html")

    elements = partition_html(url="https://example.com", encoding="cp1252")

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    ("content_type", "codec", "text"),
    [
        # -- a declared charset is used --
        ("text/html; charset=windows-1252", "cp1252", "It’s a naïve “quote” — résumé…"),
        # -- a page that declares no charset and is not UTF-8 is still read as ISO-8859-1 --
        ("text/html", "latin-1", "Le café de la gare est fermé le dimanche."),
    ],
)
def test_partition_html_from_url_keeps_decoding_a_page_that_is_not_UTF_8_as_before(
    safe_get_: Mock, content_type: str, codec: str, text: str
):
    safe_get_.return_value = http_response(f"<p>{text}</p>".encode(codec), content_type)

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    ("declared", "codec", "text"),
    [
        ("Shift_JIS", "shift_jis", "会議室の予約を確認しました。"),
        ("windows-1251", "cp1251", "Привет, как дела у вас сегодня?"),
        # -- "①", "髙" and "㈱" are in Windows code page 932, which browsers use for this name --
        ("Shift_JIS", "cp932", "①髙橋㈱の会議室を予約しました。"),
    ],
)
def test_partition_html_from_url_reads_a_page_in_the_encoding_it_declares(
    page_server: PageServer, declared: str, codec: str, text: str
):
    page_server.body = f'<html><head><meta charset="{declared}"></head><p>{text}</p>'.encode(codec)

    elements = partition_html(url=page_server.url)

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    ("declared", "content", "text"),
    [
        # -- both codecs of a pair read these bytes, but only the larger one as browsers do --
        ("gb2312", b"\xd6\xd0\xa1\xa4\xb9\xfa", "中·国"),
        ("gb2312", b"\xd6\xd0\xa1\xaa\xb9\xfa", "中—国"),
        ("Shift_JIS", b"10\x81\x6020", "10～20"),
        ("big5", b"\xa4\xa4\xc6\xa1", "中①"),
        ("iso-8859-9", "“Işık” 5 €…".encode("cp1254"), "“Işık” 5 €…"),
        ("iso-8859-11", "“สวัสดี” 5 €…".encode("cp874"), "“สวัสดี” 5 €…"),
    ],
)
def test_partition_html_from_url_prefers_the_codec_that_browsers_use_for_a_name(
    safe_get_: Mock, declared: str, content: bytes, text: str
):
    page = f'<meta charset="{declared}"><p>'.encode() + content + b"</p>"
    safe_get_.return_value = http_response(page, "text/html")

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == [text]


def test_partition_html_from_url_falls_back_to_the_declared_codec(safe_get_: Mock):
    # -- The larger codec for "big5" can't read C6 CF. A browser shows another character for these
    # -- two bytes than "big5" does, but without the fallback the whole page would be unreadable --
    text = "這是中文".encode("big5") + b"\xc6\xcf" + "網頁".encode("big5")
    page = b'<meta charset="big5"><p>' + text + b"</p>"
    safe_get_.return_value = http_response(page, "text/html")

    elements = partition_html(url="https://example.com")

    assert elements[0].text.startswith("這是中文")
    assert elements[0].text.endswith("網頁")


@pytest.mark.parametrize(
    ("declared", "codec", "text"),
    [
        # -- 0x81 is not defined in Windows-1254 or Windows-874 --
        ("iso-8859-9", "iso8859-9", "Işık\x81"),
        ("iso-8859-11", "iso8859-11", "สวัสดี\x81"),
    ],
)
def test_partition_html_from_url_falls_back_to_the_declared_ISO_8859_codec(
    safe_get_: Mock, declared: str, codec: str, text: str
):
    page = f'<meta charset="{declared}"><p>{text}</p>'.encode(codec)
    safe_get_.return_value = http_response(page, "text/html")

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    "head",
    [
        '<meta http-equiv="Content-Type" content="text/html; charset=windows-1251">',
        "<META CONTENT=text/html;charset=windows-1251 HTTP-EQUIV=content-type>",
        # -- the first attribute and the first tag count --
        '<meta charset="windows-1251" charset="koi8-r"><meta charset="koi8-r">',
        '<meta name="description" content="charset=koi8-r"><meta charset="windows-1251">',
        '<?xml version="1.0" encoding="windows-1251"?>',
        # -- the `<meta>` tag comes first, as in a browser --
        '<?xml version="1.0" encoding="koi8-r"?><meta charset="windows-1251">',
        # -- the first declaration is commented out --
        '<!-- <meta charset="koi8-r"> --><meta charset="windows-1251">',
        # -- these two are complete, empty comments --
        '<!--><meta charset="windows-1251"><!-- end -->',
        '<!---><meta charset="windows-1251"><!-- end -->',
        # -- only what is left without the comments counts towards the 2048 bytes searched --
        f'<script>{"x" * 1500}</script><!--{"x" * 1500}--><meta charset="windows-1251">',
    ],
    ids=[
        *("http-equiv", "unquoted", "first-counts", "after-a-description", "xml-declaration"),
        *("xml-and-meta", "after-a-comment", "empty-1", "empty-2", "late"),
    ],
)
def test_partition_html_from_url_finds_the_encoding_a_page_declares(safe_get_: Mock, head: str):
    text = "Привет, как дела у вас сегодня?"
    safe_get_.return_value = http_response(f"{head}<p>{text}</p>".encode("cp1251"), "text/html")

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    "head",
    [
        '<meta name="description" content="Export using charset=windows-1251">',
        '<meta content="text/html; charset=windows-1251">',
        '<meta http-equiv="refresh" content="9; url=/?charset=windows-1251">',
        '<meta data-charset="windows-1251">',
        """<script>const tag = '<meta charset="windows-1251">'</script>""",
        '<title>About <meta charset="windows-1251"></title>',
        """<div title='<meta charset="windows-1251">'></div>""",
        # -- an XML declaration has to be the first thing in the page --
        '\n<?xml version="1.0" encoding="windows-1251"?>',
        '<!-- --><?xml version="1.0" encoding="windows-1251"?>',
        # -- `HTMLParser` raises `AssertionError` for this one in older Python releases --
        "<![x[ ]]>",
        # -- only the last ">" is past the 2048 bytes searched --
        f'<style>{"x" * 2005}</style><meta charset="windows-1251">',
    ],
    ids=[
        *("description", "no-http-equiv", "other-http-equiv", "data-charset", "script", "title"),
        *("attribute", "xml-after-space", "xml-after-comment", "broken-markup", "cut-off"),
    ],
)
def test_partition_html_from_url_ignores_a_charset_that_is_not_a_declaration(
    safe_get_: Mock, head: str
):
    text = "Le café est fermé."
    safe_get_.return_value = http_response(f"{head}<p>{text}</p>".encode("latin-1"), "text/html")

    elements = partition_html(url="https://example.com")

    assert elements[-1].text == text


@pytest.mark.parametrize(
    ("content_type", "codec"),
    [
        # -- the charset in the header comes first --
        ("text/html; charset=windows-1252", "cp1252"),
        # -- and so does valid UTF-8 --
        ("text/html", "utf-8"),
    ],
)
def test_partition_html_from_url_prefers_the_header_and_UTF_8_to_the_encoding_a_page_declares(
    safe_get_: Mock, content_type: str, codec: str
):
    text = "Le café de la gare est fermé."
    page = f'<meta charset="windows-1251"><p>{text}</p>'.encode(codec)
    safe_get_.return_value = http_response(page, content_type)

    elements = partition_html(url="https://example.com")

    assert [e.text for e in elements] == [text]


@pytest.mark.parametrize(
    "head",
    [
        '<meta charset="utf-16">',
        '<meta charset="no-such-encoding">',
        # -- `codecs.lookup()` raises `ValueError` for this one --
        '<meta charset="a\0b">',
        '<!-- <meta charset="windows-1251"> -->',
        '<p>One</p><!-- not closed <meta charset="windows-1251">',
        # -- "é " is not valid Shift_JIS --
        '<meta charset="shift_jis">',
    ],
    ids=["utf-16", "unknown", "NUL", "comment", "open-comment", "not-valid"],
)
def test_partition_html_from_url_ignores_a_declaration_it_cannot_use(safe_get_: Mock, head: str):
    page = f"<p>Le café est ici.</p>{head}".encode("latin-1")
    # -- Python reads any page with an even number of bytes as UTF-16 without an error, so make the
    # -- number even for this to test anything --
    page += b" " * (len(page) % 2)
    page.decode("utf-16-le")
    safe_get_.return_value = http_response(page, "text/html")

    elements = partition_html(url="https://example.com")

    assert elements[0].text == "Le café est ici."


# ================================================================================================
# PARSING TESTS
# ================================================================================================


def test_partition_html_on_ideas_page():
    elements = partition_html(example_doc_path("ideas-page.html"))

    assert len(elements) == 1
    e = elements[0]
    # -- the essay title is an image, `<img alt="How to Get New Ideas">`, so it is text too --
    assert e == Table(
        "How to Get New Ideas January 2023 (Someone fed my essays into GPT to make something"
        " that could answer"
        "\nquestions based on them, then asked it where good ideas come from.  The"
        "\nanswer was ok, but not what I would have said. This is what I would have said.)"
        " The way to get new ideas is to notice anomalies: what seems strange,"
        "\nor missing, or broken? You can see anomalies in everyday life (much"
        "\nof standup comedy is based on this), but the best place to look for"
        "\nthem is at the frontiers of knowledge. Knowledge grows fractally."
        "\nFrom a distance its edges look smooth, but when you learn enough"
        "\nto get close to one, you'll notice it's full of gaps. These gaps"
        "\nwill seem obvious; it will seem inexplicable that no one has tried"
        "\nx or wondered about y. In the best case, exploring such gaps yields"
        "\nwhole new fractal buds.",
    )
    assert e.metadata.emphasized_text_contents is None
    assert e.metadata.link_urls is None
    assert e.metadata.text_as_html is not None


# -- element-suppression behaviors ---------------------------------------------------------------


def test_it_does_not_extract_text_in_script_tags():
    elements = partition_html(example_doc_path("example-with-scripts.html"))
    assert all("function (" not in e.text for e in elements)


def test_it_does_not_extract_text_in_style_tags():
    html_text = (
        "<html>\n"
        "<body>\n"
        "  <p><style> p { margin:0; padding:0; } </style>Lorem ipsum dolor</p>\n"
        "</body>\n"
        "</html>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Text)
    assert element.text == "Lorem ipsum dolor"


# -- image parsing behaviors ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extract_to_payload", "extract_types", "expect_base64"),
    [
        (True, ["Image"], True),
        (True, [], False),
        (True, None, False),
        (False, ["Image"], False),
    ],
)
def test_partition_html_base64_for_images(
    opts_args: dict[str, Any],
    extract_to_payload: bool,
    extract_types: Optional[list[str]],
    expect_base64: bool,
):
    base64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAUAAAAFCAYAAACNbyblAAAAHElEQVQI12P4//8/"
        "w38GIAXDIBKE0DHxgljNBAAO9TXL0Y4OHwAAAABJRU5ErkJggg=="
    )
    src = "data:image/png;base64," + base64
    alt_text = "Base64 Image"

    html = f"""
    <div class="Page">
        <img src="{src}" alt="{alt_text}">
    </div>
    """
    opts_args["text"] = html
    opts_args["extract_image_block_to_payload"] = extract_to_payload
    opts_args["extract_image_block_types"] = extract_types
    opts = HtmlPartitionerOptions(**opts_args)
    (element,) = list(_HtmlPartitioner.iter_elements(opts))

    assert element.category == ElementType.IMAGE
    assert element.text == alt_text
    if expect_base64:
        assert element.metadata.image_base64 == base64
        assert element.metadata.image_mime_type == "image/png"
    else:
        assert element.metadata.image_base64 is None
        assert element.metadata.image_mime_type is None


def test_partition_html_includes_url_for_images():
    image_url = "https://example.com/image.png"
    alt_text = "URL Image"
    # language=HTML
    html = f"""
    <div class="Page">
        <img src="{image_url}" alt="{alt_text}">
    </div>
    """
    (image,) = partition_html(
        text=html,
    )
    assert image.category == ElementType.IMAGE
    assert image.text == alt_text
    assert image.metadata.image_url == image_url


# -- table parsing behaviors ---------------------------------------------------------------------


def test_it_can_parse_a_bare_bones_table_to_a_Table_element():
    """Bare-bones means no `<thead>`, `<tbody>`, or `<tfoot>` elements."""
    html_text = (
        "<html>\n"
        "<body>\n"
        "  <table>\n"
        "    <tr><td>Lorem</td><td>Ipsum</td></tr>\n"
        "    <tr><td>Ut enim non</td><td>ad minim\nveniam quis</td></tr>\n"
        "  </table>\n"
        "</body>\n"
        "</html>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    # -- table text is joined into a single string; no row or cell boundaries are represented --
    assert element.text == "Lorem Ipsum Ut enim non ad minim\nveniam quis"
    # -- An HTML representation is also available that is longer but represents table structure.
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><td>Lorem</td><td>Ipsum</td></tr>"
        "<tr><td>Ut enim non</td><td>ad minim<br/>veniam quis</td></tr>"
        "</table>"
    )


def test_it_accommodates_column_heading_cells_enclosed_in_thead_tbody_and_tfoot_elements():
    """Cells within a `table/thead` element are included in the text and html.

    The presence of a `<thead>` element in the original also determines whether a `<thead>` element
    appears in `.text_as_html` or whether the first row of cells is simply in the body.
    """
    html_text = (
        "<html>\n"
        "<body>\n"
        "  <table>\n"
        "    <thead>\n"
        "      <tr><th>Lorem</th><th>Ipsum</th></tr>\n"
        "    </thead>\n"
        "    <tbody>\n"
        "      <tr><th>Lorem ipsum</th><td>dolor sit amet nulla</td></tr>\n"
        "      <tr><th>Ut enim non</th><td>ad minim\nveniam quis</td></tr>\n"
        "    </tbody>\n"
        "    <tfoot>\n"
        "      <tr><th>Dolor</th><td>Equis</td></tr>\n"
        "    </tfoot>\n"
        "  </table>\n"
        "</body>\n"
        "</html>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == (
        "Lorem Ipsum Lorem ipsum dolor sit amet nulla Ut enim non ad minim\nveniam quis Dolor Equis"
    )
    assert element.metadata.text_as_html == (
        "<table>"
        "<thead><tr><th>Lorem</th><th>Ipsum</th></tr></thead>"
        "<tbody>"
        "<tr><th>Lorem ipsum</th><td>dolor sit amet nulla</td></tr>"
        "<tr><th>Ut enim non</th><td>ad minim<br/>veniam quis</td></tr>"
        "</tbody>"
        "<tfoot><tr><th>Dolor</th><td>Equis</td></tr></tfoot>"
        "</table>"
    )


def test_it_does_not_emit_a_Table_element_for_a_table_with_no_text():
    html_text = (
        "<html>\n"
        "<body>\n"
        "  <table>\n"
        "    <tr><td> </td><td> </td></tr>\n"
        "    <tr><td> </td><td> </td></tr>\n"
        "  </table>\n"
        "</body>\n"
        "</html>"
    )

    assert partition_html(text=html_text) == []


def test_it_keeps_the_table_caption_in_the_text_and_html():
    html_text = (
        "<table>\n"
        '  <caption class="title">Quarterly <b>revenue</b> &amp; growth</caption>\n'
        "  <tr><th>Region</th><th>Q1</th></tr>\n"
        "  <tr><td>EMEA</td><td>4.2</td></tr>\n"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Quarterly revenue & growth Region Q1 EMEA 4.2"
    assert element.metadata.text_as_html == (
        "<table>"
        "<caption>Quarterly revenue &amp; growth</caption>"
        "<tr><th>Region</th><th>Q1</th></tr>"
        "<tr><td>EMEA</td><td>4.2</td></tr>"
        "</table>"
    )


def test_it_keeps_the_alt_text_of_an_image_in_a_table_cell():
    # -- a feature table often marks a cell with an image only, such as a check mark --
    html_text = (
        "<table>\n"
        "  <tr><th>Feature</th><th>Supported</th></tr>\n"
        '  <tr><td>Search</td><td><img src="check.png" alt="Yes"></td></tr>\n'
        '  <tr><td>Export</td><td>Partly <img src="half.png" alt="(beta)"> now</td></tr>\n'
        '  <tr><td>Sync</td><td><img src="spacer.gif"></td></tr>\n'
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Feature Supported Search Yes Export Partly (beta) now Sync"
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><th>Feature</th><th>Supported</th></tr>"
        "<tr><td>Search</td><td>Yes</td></tr>"
        "<tr><td>Export</td><td>Partly (beta) now</td></tr>"
        "<tr><td>Sync</td><td/></tr>"
        "</table>"
    )


def test_it_emits_a_Table_element_for_a_table_whose_cells_are_only_images():
    html_text = '<table><tr><td><img src="a.png" alt="Accepted"></td></tr></table>'

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Accepted"


def test_it_keeps_only_the_selected_option_of_a_dropdown_in_a_table_cell():
    html_text = (
        "<table>\n"
        "  <tr><th>Plan</th><th>Seats</th></tr>\n"
        "  <tr><td>Team <button>Upgrade</button></td>"
        "<td><select><option>5</option><option selected>10</option></select> seats</td></tr>\n"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Plan Seats Team Upgrade 10 seats"
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><th>Plan</th><th>Seats</th></tr>"
        "<tr><td>Team Upgrade</td><td>10 seats</td></tr>"
        "</table>"
    )


def test_it_keeps_every_option_of_a_dropdown_with_no_selection_in_a_table_cell():
    html_text = (
        "<table>\n"
        "  <tr><th>Plan</th><th>Seats</th></tr>\n"
        "  <tr><td>Team <button>Upgrade</button></td>"
        "<td><select><option>5</option><option>10</option></select> seats</td></tr>\n"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Plan Seats Team Upgrade 5 10 seats"
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><th>Plan</th><th>Seats</th></tr>"
        "<tr><td>Team Upgrade</td><td>5 10 seats</td></tr>"
        "</table>"
    )


@pytest.mark.parametrize(
    ("option", "expected_text"),
    [
        ('<option selected label="10"></option>', "10 seats"),
        ('<option selected label="10">ten</option>', "10 seats"),
        ('<option selected label="">ten</option>', "ten seats"),
        ("<option selected>ten</option>", "ten seats"),
    ],
)
def test_it_reads_a_selected_option_by_its_label_when_it_has_one(option: str, expected_text: str):
    html_text = (
        f"<table><tr><td><select><option>5</option>{option}</select> seats</td></tr></table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == expected_text
    assert element.metadata.text_as_html == f"<table><tr><td>{expected_text}</td></tr></table>"


def test_it_emits_a_Table_element_for_a_table_whose_only_cell_is_a_selected_option_label():
    html_text = (
        '<table><tr><td><select><option>No</option><option selected label="Yes"></option>'
        "</select></td></tr></table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Yes"
    assert element.metadata.text_as_html == "<table><tr><td>Yes</td></tr></table>"


def test_it_keeps_every_selected_option_of_a_dropdown_in_document_order():
    html_text = (
        "<table><tr><td><select multiple>"
        '<optgroup label="Small"><option selected>1</option><option>2</option></optgroup>'
        '<optgroup label="Large"><option>5</option><option selected label="10">ten</option>'
        "</optgroup></select> seats</td></tr></table>"
    )

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "1 10 seats"
    assert element.metadata.text_as_html == "<table><tr><td>1 10 seats</td></tr></table>"


def test_it_emits_a_Table_element_for_a_table_whose_only_cell_is_a_textarea():
    html_text = "<table><tr><td><textarea>Bring a laptop</textarea></td></tr></table>"

    (element,) = partition_html(text=html_text)

    assert isinstance(element, Table)
    assert element.text == "Bring a laptop"
    assert element.metadata.text_as_html == "<table><tr><td>Bring a laptop</td></tr></table>"


def test_it_does_not_emit_a_Table_element_for_a_table_with_only_a_caption():
    html_text = "<table><caption>Empty results</caption><tr><td> </td></tr></table>"

    assert partition_html(text=html_text) == []


def test_it_provides_parseable_HTML_in_text_as_html():
    html_text = (
        "<html>\n"
        "<body>\n"
        "  <table>\n"
        "    <thead>\n"
        "      <tr><th>Lorem</th><th>Ipsum</th></tr>\n"
        "    </thead>\n"
        "    <tbody>\n"
        "      <tr><th>Lorem ipsum</th><td>dolor sit amet nulla</td></tr>\n"
        "      <tr><th>Ut enim non</th><td>ad minim\nveniam quis</td></tr>\n"
        "    </tbody>\n"
        "    <tfoot>\n"
        "      <tr><th>Dolor</th><td>Equis</td></tr>\n"
        "    </tfoot>\n"
        "  </table>\n"
        "</body>\n"
        "</html>"
    )

    (element,) = partition_html(text=html_text)

    text_as_html = element.metadata.text_as_html
    assert text_as_html is not None

    html = etree.fromstring(text_as_html, etree.HTMLParser())

    assert html is not None
    # -- lxml adds the <html><body> container, that's not present in `.text_as_html` --
    assert etree.tostring(html, encoding=str) == (
        "<html><body>"
        "<table>"
        "<thead><tr><th>Lorem</th><th>Ipsum</th></tr></thead>"
        "<tbody>"
        "<tr><th>Lorem ipsum</th><td>dolor sit amet nulla</td></tr>"
        "<tr><th>Ut enim non</th><td>ad minim<br/>veniam quis</td></tr>"
        "</tbody>"
        "<tfoot><tr><th>Dolor</th><td>Equis</td></tr></tfoot>"
        "</table>"
        "</body></html>"
    )


@pytest.mark.parametrize(
    ("tag", "expected_text_as_html"),
    [
        (
            "thead",
            "<table><thead><tr><th>Header 1</th><th>Header 2</th></tr></thead></table>",
        ),
        (
            "tbody",
            "<table><tbody><tr><th>Header 1</th><th>Header 2</th></tr></tbody></table>",
        ),
        (
            "tfoot",
            "<table><tfoot><tr><th>Header 1</th><th>Header 2</th></tr></tfoot></table>",
        ),
    ],
)
def test_partition_html_parses_table_without_tbody(tag: str, expected_text_as_html: str):
    elements = partition_html(
        text=(
            f"<table>\n"
            f"  <{tag}>\n"
            f"    <tr><th>Header 1</th><th>Header 2</th></tr>\n"
            f"  </{tag}>\n"
            f"</table>"
        )
    )
    assert elements[0].metadata.text_as_html == expected_text_as_html


def test_partition_html_preserves_table_structure_in_source_order_without_other_attributes():
    html_text = (
        '<table class="source-table">'
        '<tfoot id="foot"><tr><th scope="row">F</th></tr></tfoot>'
        '<tr class="direct"><td onclick="alert(1)">D &amp; &lt;x&gt;</td></tr>'
        '<tbody><tr><td colspan="2">B1</td></tr></tbody>'
        '<tbody style="color:red"><tr></tr><tr><th rowspan="2">B2</th></tr></tbody>'
        "<thead><tr><td>H</td></tr></thead>"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert element.text == "F D & <x> B1  B2 H"
    assert element.metadata.text_as_html == (
        "<table>"
        "<tfoot><tr><th>F</th></tr></tfoot>"
        "<tr><td>D &amp; &lt;x&gt;</td></tr>"
        '<tbody><tr><td colspan="2">B1</td></tr></tbody>'
        '<tbody><tr></tr><tr><th rowspan="2">B2</th></tr></tbody>'
        "<thead><tr><td>H</td></tr></thead>"
        "</table>"
    )
    reconstructed = etree.fromstring(element.metadata.text_as_html)
    assert [node.tag for node in reconstructed.iter()] == [
        "table",
        "tfoot",
        "tr",
        "th",
        "tr",
        "td",
        "tbody",
        "tr",
        "td",
        "tbody",
        "tr",
        "tr",
        "th",
        "thead",
        "tr",
        "td",
    ]
    assert all(set(node.attrib) <= {"colspan", "rowspan"} for node in reconstructed.iter())


def test_partition_html_keeps_empty_rows_covered_by_rowspans_in_text_as_html():
    html_text = (
        "<table>"
        '<tr><td rowspan="2">A</td><td rowspan="2">B</td></tr>'
        "<tr></tr>"
        "<tr><td>C</td><td>D</td></tr>"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert element.text == "A B  C D"
    assert element.metadata.text_as_html == (
        "<table>"
        '<tr><td rowspan="2">A</td><td rowspan="2">B</td></tr>'
        "<tr></tr>"
        "<tr><td>C</td><td>D</td></tr>"
        "</table>"
    )


def test_partition_html_keeps_colspan_and_rowspan_of_merged_cells_in_text_as_html():
    html_text = (
        "<table>"
        '<tr><th colspan="2">Name</th><th rowspan=" 2 ">Total</th></tr>'
        "<tr><th>First</th><th>Last</th></tr>"
        '<tr><td colspan="1">Ada</td><td rowspan="0">Lovelace</td><td colspan="x">10</td></tr>'
        '<tr><td colspan="-3">Alan</td><td colspan="99999">20</td></tr>'
        '<tr><td colspan="+2">Grace</td><td rowspan="3px">Hopper</td></tr>'
        '<tr><td colspan="\t2.5">Katherine</td><td rowspan="004abc">Johnson</td></tr>'
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert element.metadata.text_as_html == (
        "<table>"
        '<tr><th colspan="2">Name</th><th rowspan="2">Total</th></tr>'
        "<tr><th>First</th><th>Last</th></tr>"
        '<tr><td>Ada</td><td rowspan="0">Lovelace</td><td>10</td></tr>'
        '<tr><td>Alan</td><td colspan="1000">20</td></tr>'
        '<tr><td colspan="2">Grace</td><td rowspan="3">Hopper</td></tr>'
        '<tr><td colspan="2">Katherine</td><td rowspan="4">Johnson</td></tr>'
        "</table>"
    )


def test_partition_html_ignores_non_ascii_and_invalid_table_spans():
    html_text = (
        "<table>"
        '<tr><td colspan="٢" rowspan="²">Name</td>'
        '<td colspan="\u00a02" rowspan="+ 2">Value</td></tr>'
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert element.text == "Name Value"
    assert element.metadata.text_as_html == "<table><tr><td>Name</td><td>Value</td></tr></table>"


def test_partition_html_reduces_a_nested_table_to_its_text_placed_in_the_cell_that_contains_it():
    html_text = (
        "<table>\n"
        " <tr>\n"
        "  <td>\n"
        "   <table>\n"
        "     <tr><td>foo</td><td>bar</td></tr>\n"
        "     <tr><td>baz</td><td>bng</td></tr>\n"
        "   </table>\n"
        "  </td>\n"
        "  <td>\n"
        "   <table>\n"
        "     <tr><td>fizz</td><td>bang</td></tr>\n"
        "   </table>\n"
        "  </td>\n"
        " </tr>\n"
        "</table>"
    )

    (element,) = partition_html(text=html_text)

    assert element == Table("foo bar baz bng fizz bang")
    assert element.metadata.text_as_html == (
        "<table><tr><td>foo bar baz bng</td><td>fizz bang</td></tr></table>"
    )


def test_partition_html_accommodates_tds_with_child_elements():
    """Like this example from an SEC 10k filing."""
    html_text = (
        "<table>\n"
        " <tr>\n"
        "  <td></td>\n"
        "  <td></td>\n"
        " </tr>\n"
        " <tr>\n"
        "  <td>\n"
        "   <p>\n"
        "    <span>\n"
        '     <ix:nonNumeric id="F_be4cc145-372a-4689-be60-d8a70b0c8b9a"'
        ' contextRef="C_1de69f73-df01-4830-8af0-0f11b469bc4a" name="dei:DocumentAnnualReport"'
        ' format="ixt-sec:boolballotbox">\n'
        "     <span>&#9746;</span>\n"
        "     </ix:nonNumeric>\n"
        "    </span>\n"
        "   </p>\n"
        "  </td>\n"
        "  <td>\n"
        "   <p>\n"
        "    <span>ANNUAL REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES EXCHANGE"
        " ACT OF 1934</span>\n"
        "   </p>\n"
        "  </td>\n"
        " </tr>\n"
        "</table>\n"
    )

    (element,) = partition_html(text=html_text)

    assert element == Table(
        "☒ ANNUAL REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES EXCHANGE ACT OF 1934"
    )
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><td/><td/></tr>"
        "<tr><td>☒</td><td>ANNUAL REPORT PURSUANT TO SECTION 13 OR 15(d) OF THE SECURITIES"
        " EXCHANGE ACT OF 1934</td></tr>"
        "</table>"
    )


# -- other element-specific behaviors ------------------------------------------------------------


def test_partition_html_recognizes_h1_to_h6_as_Title_with_category_depth():
    html_text = (
        "<p>This is narrative text, it's long, flows and has meaning</p>\n"
        "<h1>This heading is a title, even though it's long, flows and has meaning</h1>\n"
        "<h2>A heading that is at the second level</h2>\n"
        "<h3>Finally, the third heading</h3>\n"
        "<h4>December 1-17, 2017</h4>\n"
        "<h5>email@example.com</h5>\n"
        "<h6>* bullet point</h6>\n"
        "<h3><li>- invalidly nested list item</li></h3>\n"
    )

    elements = partition_html(text=html_text)

    assert len(elements) == 8
    e = elements[0]
    assert e == NarrativeText("This is narrative text, it's long, flows and has meaning")
    assert e.metadata.category_depth is None
    e = elements[1]
    assert e == Title("This heading is a title, even though it's long, flows and has meaning")
    assert e.metadata.category_depth == 0
    e = elements[2]
    assert e == Title("A heading that is at the second level")
    assert e.metadata.category_depth == 1
    e = elements[3]
    assert e == Title("Finally, the third heading")
    assert e.metadata.category_depth == 2
    e = elements[4]
    assert e == Title("December 1-17, 2017")
    assert e.metadata.category_depth == 3
    e = elements[5]
    assert e == Title("email@example.com")
    assert e.metadata.category_depth == 4
    e = elements[6]
    assert e == Title("* bullet point")
    assert e.metadata.category_depth == 5
    e = elements[7]
    assert e == ListItem("- invalidly nested list item")
    # -- an `<li>` outside any list is still a list item --
    assert e.metadata.category_depth == 1


def test_partition_html_with_widely_encompassing_pre_tag():
    elements = partition_html(example_doc_path("fake-html-pre.htm"))

    print(f"{len(elements)=}")
    assert len(elements) > 0
    assert clean_extra_whitespace(elements[0].text).startswith("[107th Congress Public Law 56]")
    assert isinstance(elements[0], CodeSnippet)
    assert elements[0].metadata.filetype == "text/html"
    assert elements[0].metadata.filename == "fake-html-pre.htm"


def test_pre_tag_parsing_respects_order():
    assert partition_html(
        text=(
            "<pre>The Big Brown Bear</pre>\n"
            "<div>The big brown bear is growling.</div>\n"
            "<pre>The big brown bear is sleeping.</pre>\n"
            "<div>The Big Blue Bear</div>\n"
        )
    ) == [
        CodeSnippet("The Big Brown Bear"),
        NarrativeText("The big brown bear is growling."),
        CodeSnippet("The big brown bear is sleeping."),
        Text("The Big Blue Bear"),
    ]


def test_partition_html_br_tag_parsing():
    html_text = (
        "<!DOCTYPE html>\n"
        "<html>\n"
        "<body>\n"
        "<div>\n"
        "  <h1>Header 1</h1>\n"
        "  <p>Text</p>\n"
        "  <h2>Header 2</h2>\n"
        "  <pre>\n"
        "    <b>Param1</b> = Y<br><b>Param2</b> = 1<br><b>Param3</b> = 2<br><b>Param4</b> = A\n"
        "    <br><b>Param5</b> = A,B,C,D,E<br><b>Param6</b> = 7<br><b>Param7</b> = Five<br>\n"
        "  </pre>\n"
        "</div>\n"
        "</body>\n"
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    assert elements == [
        Title("Header 1"),
        Text("Text"),
        Title("Header 2"),
        CodeSnippet(
            "    Param1 = Y\nParam2 = 1\nParam3 = 2\nParam4 = A\n    \nParam5 = A,B,C,D,E\n"
            "Param6 = 7\nParam7 = Five\n\n  "
        ),
    ]

    e = elements[3]
    assert e.metadata.emphasized_text_contents == [
        "Param1",
        "Param2",
        "Param3",
        "Param4",
        "Param5",
        "Param6",
        "Param7",
    ]
    assert e.metadata.emphasized_text_tags == ["b", "b", "b", "b", "b", "b", "b"]


def test_partition_html_tag_tail_parsing():
    html_text = (
        "<html>\n"
        "<body>\n"
        "<div>\n"
        "    Head\n"
        "    <div><span>Nested</span></div>\n"
        "    Tail\n"
        "</div>\n"
        "</body>\n"
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    assert elements == [Text("Head"), Text("Nested"), Text("Tail")]


def test_partition_html_keeps_the_text_of_font_elements():
    """`<font>` is not a registered element but is still common, in email bodies especially."""
    html_text = (
        "<div>\n"
        '  <p><font face="Arial"><b>From:</b> Maria Lopez</font> (Procurement)</p>\n'
        '  <font size="2">\n'
        "    <p>The vendor confirmed the delivery date.</p>\n"
        "    <p>Please sign the revised purchase order by Friday.</p>\n"
        "  </font>\n"
        "</div>\n"
    )

    elements = partition_html(text=html_text)

    assert [e.text for e in elements] == [
        "From: Maria Lopez (Procurement)",
        "The vendor confirmed the delivery date.",
        "Please sign the revised purchase order by Friday.",
    ]
    assert elements[0].metadata.emphasized_text_contents == ["From:"]


@pytest.mark.parametrize(
    ("html", "expected_text"),
    [
        (
            "<p>首都は<ruby>東京<rp>(</rp><rt>とうきょう</rt><rp>)</rp></ruby>です。"
            "<ruby>漢<rt>かん</rt>字<rt>じ</rt></ruby></p>",
            "首都は東京です。漢字",
        ),
        # -- `</rt>` and `</rp>` may be omitted before another ruby part or `</ruby>` --
        (
            "<p>首都は<ruby>東<rp>(<rt>とう<rp>)</rp>京<rp>(<rt>きょう<rp>)</rp></ruby>です</p>",
            "首都は東京です",
        ),
        ("<p>前<ruby>漢<rp>(<rt>かん</rt>字<rt>じ</rt></ruby>後ろの文</p>", "前漢字後ろの文"),
        ("<p><ruby>漢<rp>(<rt>かん<rp>)</rp>字<rp>(<rt>じ<rp>)</ruby></p>", "漢字"),
        ("<p><ruby>東<rt>とう<rb>京<rt>きょう</ruby>です</p>", "東京です"),
    ],
)
def test_partition_html_leaves_ruby_text_out_but_keeps_the_base_text(html: str, expected_text: str):
    assert [e.text for e in partition_html(text=html)] == [expected_text]


@pytest.mark.parametrize(
    ("html", "expected_texts"),
    [
        (
            "<p>前<ruby>東<rt>とう<p>次の段落です</p><p>続き</p>",
            ["前東", "次の段落です", "続き"],
        ),
        (
            "<div><ruby>東京<rp>(<rt>とう<p>次の段落です</p>後の文<b>です</b></ruby></div><p>続き</p>",
            ["東京", "次の段落です", "後の文です", "続き"],
        ),
        # -- the block is inside phrasing that was left open in the annotation --
        (
            "<div><ruby>東京<rt><b>と<i>う<p>次の段落です</p>後</i>の</b>文</rt></ruby>です</div>",
            ["東京", "次の段落です", "後の文です"],
        ),
        (
            "<p>前<ruby>東<rt>とう<table><tr><td>表</td></tr></table><p>続き</p>",
            ["前東", "表", "続き"],
        ),
        # -- a one-character base is kept though the blocks end up inside its `<ruby>` --
        (
            "<p><ruby>東<rt>とう<p>次の段落です</p><p>続き</p>",
            ["東", "次の段落です", "続き"],
        ),
    ],
)
def test_partition_html_keeps_blocks_after_an_unclosed_ruby_annotation(
    html: str, expected_texts: list[str]
):
    assert [e.text for e in partition_html(text=html)] == expected_texts


@pytest.mark.parametrize(
    ("html", "expected_html"),
    [
        (
            "<table><tr><td><ruby>大阪<rt>おおさか<td>second</td></tr>"
            "<tr><td>row 2</td></tr></table>",
            "<table><tr><td>大阪</td><td>second</td></tr><tr><td>row 2</td></tr></table>",
        ),
        (
            "<table><tr><td><ruby>大阪<rt>おおさか<tr><td>row 2</td></tr></table>",
            "<table><tr><td>大阪</td></tr><tr><td>row 2</td></tr></table>",
        ),
        (
            "<table><thead><tr><th><ruby>大<rt>おお<th>B<tbody><tr><td>c</td></tr></table>",
            "<table><thead><tr><th>大</th><th>B</th></tr></thead>"
            "<tbody><tr><td>c</td></tr></tbody></table>",
        ),
        (
            "<table><caption><ruby>大<rt>おお<tr><td>x</td></tr></table>",
            "<table><caption>大</caption><tr><td>x</td></tr></table>",
        ),
        # -- each cell leaves its own annotation open --
        (
            "<table><tr><td><ruby>東<rt>とう<td><ruby>京<rt>きょう<td>都</td></tr></table>",
            "<table><tr><td>東</td><td>京</td><td>都</td></tr></table>",
        ),
    ],
)
def test_partition_html_keeps_table_parts_after_an_unclosed_ruby_annotation(
    html: str, expected_html: str
):
    (table,) = partition_html(text=html)

    assert table.metadata.text_as_html == expected_html


@pytest.mark.parametrize("tag", ["p", "div", "dt"])
def test_partition_html_keeps_a_block_with_a_single_annotated_character(tag: str):
    elements = partition_html(
        text=(
            f"<p>前の文です。</p><{tag}><ruby>嘘<rp>(</rp><rt>うそ</rt><rp>)</rp></ruby></{tag}>"
            "<p>後の文です。</p>"
        )
    )

    assert [e.text for e in elements] == ["前の文です。", "嘘", "後の文です。"]


def test_partition_html_still_skips_a_single_character_outside_the_ruby_annotation():
    elements = partition_html(text="<div>|<p><ruby>嘘<rt>うそ</rt></ruby></p>|</div>")

    assert [e.text for e in elements] == ["嘘"]


@pytest.mark.parametrize(
    ("html", "expected_texts"),
    [
        # -- an image in the annotation, like one for a character outside the character set --
        ('<div><ruby><img src="g.png">野<rt>の</rt></ruby></div>', ["", "野"]),
        ('<p><ruby>東<img src="g.png">京<rt>とうきょう</rt></ruby></p>', ["東", "", "京"]),
        ('<p><a href="/a"><ruby>嘘<rt>うそ</rt></ruby></a></p>', ["嘘"]),
        ("<p><ruby><ruby>嘘<rt>うそ</rt></ruby><rt>lie</rt></ruby></p>", ["嘘"]),
        # -- truncated markup leaves the text after the block inside the `<ruby>` --
        ("<div><ruby>東<rt>とう<p>次の段落です</p>|</div>", ["東", "次の段落です"]),
    ],
)
def test_partition_html_keeps_a_single_annotated_character_next_to_other_content(
    html: str, expected_texts: list[str]
):
    assert [e.text for e in partition_html(text=html)] == expected_texts


def test_table_parts_nested_in_many_ruby_parts_are_each_listed_once():
    root = etree.fromstring("<rt>" * 50 + "<td>x" * 20, parser_module.html_parser)

    table_parts = parser_module._table_parts_in_ruby(root)

    assert len(table_parts) == 20
    assert table_parts == list(root.iter("td"))


def test_partition_html_leaves_ruby_text_out_of_table_cells():
    (table,) = partition_html(
        text=(
            "<table><tr><td><ruby>東京<rp>(</rp><rt>とうきょう</rt><rp>)</rp></ruby></td>"
            "<td><ruby>大阪<rp>(<rt>おおさか<rp>)</ruby></td></tr></table>"
        )
    )

    assert table.text == "東京 大阪"
    assert table.metadata.text_as_html is not None
    assert "とうきょう" not in table.metadata.text_as_html
    assert "おおさか" not in table.metadata.text_as_html


def test_partition_html_keeps_inline_xbrl_facts_but_not_the_hidden_xbrl_header():
    """SEC filings are Inline XBRL; a fact can wrap a number or a whole note, tables included."""
    html_text = (
        "<body>\n"
        '<div style="display:none">\n'
        "  <ix:header>\n"
        "    <ix:hidden>\n"
        '      <ix:nonNumeric name="dei:AmendmentFlag" contextRef="c-1">false</ix:nonNumeric>\n'
        "    </ix:hidden>\n"
        "    <ix:resources>\n"
        '      <xbrli:context id="c-1"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/'
        'CIK">0000013156</xbrli:identifier></xbrli:entity></xbrli:context>\n'
        "    </ix:resources>\n"
        "  </ix:header>\n"
        "</div>\n"
        '<p>Revenue was $<ix:nonFraction name="us-gaap:Revenues" contextRef="c-1" unitRef="usd"'
        ' decimals="0">19,984,378</ix:nonFraction> for the year.</p>\n'
        '<ix:nonNumeric name="us-gaap:InventoryDisclosureTextBlock" contextRef="c-1">\n'
        "  <p>NOTE 4. INVENTORY</p>\n"
        "  <p>Inventory consisted of the following as of December 31, 2021:</p>\n"
        "  <table><tr><td>Finished goods</td><td>$ 356,928</td></tr></table>\n"
        "</ix:nonNumeric>\n"
        "</body>\n"
    )

    elements = partition_html(text=html_text)

    assert [e.text for e in elements] == [
        "Revenue was $19,984,378 for the year.",
        "NOTE 4. INVENTORY",
        "Inventory consisted of the following as of December 31, 2021:",
        "Finished goods $ 356,928",
    ]
    assert isinstance(elements[3], Table)


@pytest.mark.parametrize("wrapper", ["<font size='2'>{}</font>", "<my-card>{}</my-card>"])
def test_partition_html_keeps_each_formula_once_inside_an_unrecognized_element(wrapper: str):
    html = "<div>{}</div>".format(
        wrapper.format(
            "The error rate is"
            " <math><semantics><mrow><mn>10</mn></mrow>"
            '<annotation encoding="application/x-tex">10^{-4}</annotation></semantics></math>'
            " and the loss is"
            ' <span class="katex">'
            '<span class="katex-mathml"><math alttext="x^2"><semantics>'
            "<msup><mi>x</mi><mn>2</mn></msup>"
            '<annotation encoding="application/x-tex">x^2</annotation>'
            "</semantics></math></span>"
            '<span class="katex-html" aria-hidden="true">'
            '<span class="base"><span>x</span><span>2</span></span>'
            "</span></span>"
            " per token."
        )
    )

    elements = partition_html(text=html)

    assert [e.text for e in elements] == [
        "The error rate is 10^{-4} and the loss is x^2 per token."
    ]


@pytest.mark.parametrize("wrapper", ["<font size='2'>{}</font>", "<my-card>{}</my-card>"])
def test_partition_html_keeps_katex_html_of_unusable_mathml_inside_an_unrecognized_element(
    wrapper: str,
):
    html = "<div>{}</div>".format(
        wrapper.format(
            "Before"
            ' <span class="katex">'
            '<span class="katex-mathml"><math><semantics><mi>x</mi></semantics></math></span>'
            '<span class="katex-html" aria-hidden="true">'
            '<span class="base"><span>x</span><span>2</span></span>'
            "</span></span>"
            " After"
        )
    )

    elements = partition_html(text=html)

    assert [e.text for e in elements] == ["Before x2 After"]


@pytest.mark.parametrize("wrapper", ["<font size='2'>{}</font>", "<my-card>{}</my-card>"])
def test_partition_html_keeps_display_math_boundaries_inside_an_unrecognized_element(
    wrapper: str,
):
    html = '<div data-page-number="7">{}</div>'.format(
        wrapper.format('Before<math display="block" alttext="x=1"></math>After')
    )

    elements = partition_html(text=html)

    assert [e.text for e in elements] == ["Before", "x=1", "After"]
    assert [e.metadata.page_number for e in elements] == [7, 7, 7]


# -- parsing edge cases --------------------------------------------------------------------------


def test_partition_html_from_text_works_with_empty_string():
    assert partition_html(text="") == []


@pytest.mark.parametrize(
    "html", ["<!-- c -->", "<?php echo 1 ?>", "  <!-- a --> <!-- b -->  ", "<!DOCTYPE html>"]
)
def test_partition_html_from_text_works_with_a_document_without_a_root_element(html: str):
    assert partition_html(text=html) == []


def test_partition_html_accommodates_block_item_nested_inside_phrasing_element():
    html_text = """
    <div>
      We start out normally
      <cite>
        and then add a citation
        <p>But whoa, this is a paragraph inside a phrasing element.</p>
        so we close the first element at the start of the block element and emit it, then we
        <b>emit</b> the block element,
      </cite>
      and then start a new element for the tail and whatever phrasing follows it.
    </div>
    """

    elements = partition_html(text=html_text)

    assert elements == [
        NarrativeText("We start out normally and then add a citation"),
        NarrativeText("But whoa, this is a paragraph inside a phrasing element."),
        NarrativeText(
            "so we close the first element at the start of the block element and emit it,"
            " then we emit the block element,"
            " and then start a new element for the tail and whatever phrasing follows it."
        ),
    ]
    assert elements[2].metadata.emphasized_text_contents == ["emit"]
    assert elements[2].metadata.emphasized_text_tags == ["b"]


def test_partition_html_handles_anchor_with_nested_block_item():
    html_text = """
    <div>
      O Deep Thought
      <a href="http://eie.io">
        computer, he said,
        <p>The task we have designed you to perform is this.</p>
        We want you to tell us....
      </a>
      he paused,
    </div>
    """

    elements = partition_html(text=html_text)

    assert [e.text for e in elements] == [
        "O Deep Thought computer, he said,",
        "The task we have designed you to perform is this.",
        "We want you to tell us.... he paused,",
    ]
    link_annotated_element = elements[0]
    assert link_annotated_element.metadata.link_texts == ["computer, he said,"]
    assert link_annotated_element.metadata.link_urls == ["http://eie.io"]
    assert all(e.metadata.link_texts is None for e in elements[1:])
    assert all(e.metadata.link_urls is None for e in elements[1:])


def test_containers_with_text_are_processed():
    html_text = (
        '<div dir=3D"ltr">Hi All,\n'
        "  <div><br></div>\n"
        "  <div>Get excited for our first annual family day!</div>\n"
        '  <div>Best.<br clear="all">\n'
        "    <div><br></div>\n"
        "    -- <br>\n"
        '    <div dir=3D"ltr">\n'
        '      <div dir=3D"ltr">Dino the Datasaur<div>\n'
        "      Unstructured Technologies<br>\n"
        "      <div>Data Scientist</div>\n"
        "      <div>Doylestown, PA 18901</div>\n"
        "      <div><br></div>\n"
        "    </div>\n"
        "  </div>\n"
        "  See you there!\n"
        "</div>\n"
    )

    elements = partition_html(text=html_text)

    assert elements == [
        Text("Hi All,"),
        NarrativeText("Get excited for our first annual family day!"),
        Text("Best."),
        Text("--"),
        Text("Dino the Datasaur"),
        Text("Unstructured Technologies"),
        Text("Data Scientist"),
        Address("Doylestown, PA 18901"),
        NarrativeText("See you there!"),
    ]


def test_html_grabs_bulleted_text_in_tags():
    html_text = (
        "<html>\n"
        "  <body>\n"
        "    <ol>\n"
        "      <li>Happy Groundhog's day!</li>\n"
        "      <li>Looks like six more weeks of winter ...</li>\n"
        "    </ol>\n"
        "  </body>\n"
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    assert elements == [
        ListItem("Happy Groundhog's day!"),
        ListItem("Looks like six more weeks of winter ..."),
    ]


def test_html_grabs_bulleted_text_in_paras():
    html_text = (
        "<html>\n"
        "  <body>\n"
        "    <p>\n"
        "      <span>&#8226; Happy Groundhog's day!</span>\n"
        "    </p>\n"
        "    <p>\n"
        "      <span>&#8226; Looks like six more weeks of winter ...</span>\n"
        "    </p>\n"
        "  </body>\n"
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    # -- bullet characters are removed --
    assert elements == [
        ListItem("Happy Groundhog's day!"),
        ListItem("Looks like six more weeks of winter ..."),
    ]


def test_joins_tag_text_correctly():
    elements = partition_html(text="<p>A mag<i>ic</i>al day</p>")
    assert elements == [Text("A magical day")]


def test_sample_doc_with_emoji():
    elements = partition_html(text='<html charset="unicode">\n<p>Hello again 😀</p>\n</html>')
    assert elements == [NarrativeText("Hello again 😀")]


def test_only_text_and_no_elements_in_body():
    elements = partition_html(text="<body>Hello</body>")
    assert elements == [Text("Hello")]


def test_text_before_elements_in_body():
    elements = partition_html(text="<body>Hello<p>World</p></body>")
    assert elements == [Text("Hello"), Text("World")]


def test_line_break_in_container():
    elements = partition_html(text="<div>Hello<br/>World</div>")
    assert elements == [Text("Hello World")]


@pytest.mark.parametrize("tag", ["del", "form", "noscript"])
def test_exclude_tag_types(tag: str):
    html_text = f"<body>\n  <{tag}>\n    There is some text here.\n  </{tag}>\n</body>\n"

    elements = partition_html(text=html_text)

    assert elements == []


# ================================================================================================
# OTHER ARGS
# ================================================================================================

# -- `chunking_strategy` arg ---------------------------------------------------------------------


def test_partition_html_can_chunk_while_partitioning():
    file_path = example_doc_path("example-10k-1p.html")
    chunks = partition_html(file_path, chunking_strategy="by_title")
    chunks_2 = chunk_by_title(partition_html(file_path))
    assert all(isinstance(c, (CompositeElement, Table, TableChunk)) for c in chunks)
    assert chunks == chunks_2


# -- `skip_headers_and_footers` arg --------------------------------------------------------------


def test_partition_html_can_skip_headers_and_footers():
    assert partition_html(
        text=(
            "<html>\n"
            "  <header>\n"
            "    <p>Header</p>\n"
            "  </header>\n"
            "  <body>\n"
            "    <h1>My First Heading</h1>\n"
            "    <p>It was a dark and stormy night. No one was around.</p>\n"
            "  </body>\n"
            "  <footer>\n"
            "    <p>Footer</p>\n"
            "  </footer>\n"
            "</html>\n"
        ),
        skip_headers_and_footers=True,
    ) == [
        Title("My First Heading"),
        NarrativeText("It was a dark and stormy night. No one was around."),
    ]


# -- `unique_element_ids` arg --------------------------------------------------------------------


def test_all_element_ids_are_unique():
    ids = [e.id for e in partition_html(example_doc_path("fake-html-with-duplicate-elements.html"))]
    assert len(ids) == len(set(ids))


def test_element_ids_are_deterministic():
    ids = [e.id for e in partition_html("example-docs/fake-html-with-duplicate-elements.html")]
    ids_2 = [e.id for e in partition_html("example-docs/fake-html-with-duplicate-elements.html")]
    assert ids == ids_2


# ================================================================================================
# METADATA BEHAVIORS
# ================================================================================================

# -- .metadata.category_depth + parent_id --------------------------------------------------------


def test_partition_html_records_hierarchy_metadata():
    elements = partition_html(
        text=(
            "<html>\n"
            "  <p>Preamble gets no category_depth or parent_id</p>\n"
            "  <h1>Heading gets category_depth but no parent_id</h1>\n"
            "  <p>Body paragraph gets parent_id but no category_depth</p>\n"
            "  <ul>\n"
            "    <li>List item gets category_depth and parent_id</li>\n"
            "    <li>Second list item gets category_depth and parent_id</li>\n"
            "  </ul>\n"
            "  <p>Body paragraph after list gets parent_id but no category_depth</p>\n"
            "</html>\n"
        )
    )

    assert len(elements) == 6
    e = elements[0]
    assert isinstance(e, NarrativeText)
    assert e.text == "Preamble gets no category_depth or parent_id"
    assert e.metadata.category_depth is None
    assert e.metadata.parent_id is None
    e = elements[1]
    assert isinstance(e, Title)
    assert e.text == "Heading gets category_depth but no parent_id"
    assert e.metadata.category_depth == 0
    assert e.metadata.parent_id is None
    e = elements[2]
    assert isinstance(e, NarrativeText)
    assert e.text == "Body paragraph gets parent_id but no category_depth"
    assert e.metadata.category_depth is None
    assert e.metadata.parent_id == elements[1].id
    e = elements[3]
    assert isinstance(e, ListItem)
    assert e.text == "List item gets category_depth and parent_id"
    assert e.metadata.category_depth == 1
    assert e.metadata.parent_id == elements[1].id
    e = elements[4]
    assert isinstance(e, ListItem)
    assert e.text == "Second list item gets category_depth and parent_id"
    assert e.metadata.category_depth == 1
    assert e.metadata.parent_id == elements[1].id
    e = elements[5]
    assert isinstance(e, NarrativeText)
    assert e.text == "Body paragraph after list gets parent_id but no category_depth"
    assert e.metadata.category_depth is None
    assert e.metadata.parent_id == elements[1].id


def test_partition_html_keeps_a_multi_block_list_item_as_a_list_item_with_children():
    first, continuation, second = partition_html(
        text="<ul><li><p>First item.</p><p>Continuation.</p></li><li>Second item.</li></ul>",
        languages=[""],
    )

    assert first.category == second.category == "ListItem"
    assert continuation.category != "ListItem"
    assert continuation.metadata.parent_id == first.id
    assert second.metadata.parent_id is None


@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_links_list_item_children_with_both_kinds_of_element_id(
    unique_element_ids: bool,
):
    # -- repeated text checks each link resolves to the right element, not one with the same text --
    elements = partition_html(
        text=(
            "<ul>"
            "<li><p>Same item text.</p><p>Same child text.</p></li>"
            "<li><p>Same item text.</p><p>Same child text.</p></li>"
            "</ul>"
        ),
        unique_element_ids=unique_element_ids,
    )

    assert [e.category for e in elements[::2]] == ["ListItem", "ListItem"]
    assert len({e.id for e in elements}) == 4
    assert elements[1].metadata.parent_id == elements[0].id
    assert elements[3].metadata.parent_id == elements[2].id


def test_partition_html_produces_the_same_list_item_links_on_each_run():
    html = "<ul><li><p>First item.</p><p>Continuation.</p></li></ul>"

    first_run = partition_html(text=html)
    second_run = partition_html(text=html)

    assert [e.id for e in first_run] == [e.id for e in second_run]
    assert first_run[1].metadata.parent_id == second_run[1].metadata.parent_id == first_run[0].id


def test_partition_html_list_item_children_round_trip_through_JSON():
    elements = partition_html(
        text=(
            "<ul><li><p>First item.</p><p>Continuation.</p>"
            "<table><tr><td>cell text</td></tr></table>"
            '<img src="https://example.com/image.png" alt="picture"></li></ul>'
        )
    )

    assert [e.metadata.parent_id for e in elements[1:]] == [elements[0].id] * 3
    assert_round_trips_through_JSON(elements)


def test_partition_html_keeps_the_image_payload_of_a_list_item_child():
    item, image = partition_html(
        text=(
            "<ul><li><p>First item.</p>"
            '<img src="data:image/png;base64,iVBORw0KGgo=" alt="picture"></li></ul>'
        ),
        extract_image_block_to_payload=True,
        extract_image_block_types=["Image"],
    )

    assert image.category == ElementType.IMAGE
    assert image.metadata.image_base64 == "iVBORw0KGgo="
    assert image.metadata.image_mime_type == "image/png"
    assert image.metadata.parent_id == item.id


def test_partition_html_combines_list_item_links_with_heading_hierarchy():
    heading, item, continuation, nested, nested_continuation, after_list = partition_html(
        text=(
            "<h1>Heading</h1>"
            "<ul><li><p>Outer item.</p><p>Outer continuation.</p>"
            "<ul><li><p>Nested item.</p><p>Nested continuation.</p></li></ul>"
            "</li></ul>"
            "<p>Text after the list is not part of the last list item.</p>"
        ),
        languages=[""],
    )

    assert heading.category == "Title"
    assert item.metadata.parent_id == heading.id
    assert continuation.metadata.parent_id == item.id
    assert nested.metadata.parent_id == item.id
    assert nested_continuation.metadata.parent_id == nested.id
    assert after_list.metadata.parent_id == heading.id


@pytest.mark.parametrize(
    "first_list",
    [
        "<ul><li>First item.<p>Continuation.</p></li></ul>",
        "<ul><li><p>First item.</p><ul><li>Nested item.</li></ul></li></ul>",
        "<ul><li><p>First item.</p><p></p></li></ul>",
        "<ul><li><div><p>First item.</p></div></li></ul>",
        "<ul><li>First item.</li></ul>",
        "<menu><li>First item.<p>Continuation.</p></li></menu>",
        # -- a list item outside any list --
        "<div><li>First item.<p>Continuation.</p></li></div>",
        "<div><li><p>First item.</p><ul><li>Nested item.</li></ul></li></div>",
        "<div><li><p>First item.</p><p></p></li></div>",
        "<div><li>First item.</li></div>",
    ],
)
@pytest.mark.parametrize(
    "later_list",
    [
        "<ul><li><ul><li>Unrelated next item.</li></ul></li></ul>",
        "<dl><dt><ul><li>Unrelated next item.</li></ul></dt></dl>",
    ],
)
@pytest.mark.parametrize("heading", ["", "<h1>Heading</h1>"])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_does_not_nest_an_item_of_a_later_list_under_an_item_of_an_earlier_list(
    unique_element_ids: bool, heading: str, later_list: str, first_list: str
):
    elements = partition_html(
        text=f'<div data-page-number="1">{heading}{first_list}{later_list}</div>',
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    heading_id = elements[0].id if heading else None
    item = next(e for e in elements if e.text == "First item.")
    unrelated = elements[-1]
    assert item.category == unrelated.category == "ListItem"
    assert item.metadata.parent_id == heading_id
    assert unrelated.metadata.parent_id == heading_id
    for element in elements:
        if element not in (item, unrelated) and element.id != heading_id:
            assert element.metadata.parent_id == item.id

    html = elements_to_html(elements)

    first_li = next(
        li for li in BeautifulSoup(html, "html.parser").find_all("li") if "First" in li.text
    )
    assert "Unrelated next item." not in first_li.text
    assert "Unrelated next item." in html


@pytest.mark.parametrize("inner_item", ["• Inner item.", "<p>• Inner item.</p>"])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_nests_a_list_under_an_item_formed_after_an_image(
    unique_element_ids: bool, inner_item: str
):
    outer, image, inner, deep = partition_html(
        text=(
            '<ul data-page-number="1"><li>Outer item.<ul><li>'
            f'<img src="https://example.com/icon.png" alt="icon">{inner_item}'
            "<ul><li>Deep item.</li></ul></li></ul></li></ul>"
        ),
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    assert [e.category for e in (outer, inner, deep)] == ["ListItem"] * 3
    assert image.metadata.parent_id == outer.id
    assert inner.metadata.parent_id == outer.id
    assert deep.metadata.parent_id == inner.id

    html = elements_to_html([outer, image, inner, deep])

    inner_li = next(
        li
        for li in BeautifulSoup(html, "html.parser").find_all("li")
        if li.text.strip().startswith("Inner item.")
    )
    assert "Deep item." in inner_li.text


@pytest.mark.parametrize("heading", ["", "<h1>Heading</h1>"])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_does_not_nest_later_items_under_a_bulleted_paragraph_in_a_list_item(
    unique_element_ids: bool, heading: str
):
    elements = partition_html(
        text=(
            f'<div data-page-number="1">{heading}'
            "<ul><li>First item.<p>• Bulleted paragraph.</p></li><li>Second item.</li></ul>"
            "<ul><li>Item of a later list.</li></ul></div>"
        ),
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    *headings, first, bulleted, second, later = elements
    heading_id = headings[0].id if headings else None
    assert bulleted.category == "ListItem"
    assert bulleted.metadata.parent_id == first.id
    assert [e.metadata.category_depth for e in (first, bulleted, second, later)] == [1, 2, 1, 1]
    assert second.metadata.parent_id == heading_id
    assert later.metadata.parent_id == heading_id

    html = elements_to_html(elements)

    first_li = next(
        li
        for li in BeautifulSoup(html, "html.parser").find_all("li")
        if li.text.strip().startswith("First item.")
    )
    assert "Bulleted paragraph." in first_li.text
    assert "Second item." not in first_li.text
    assert "Item of a later list." not in first_li.text


@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_keeps_the_content_of_an_item_out_of_a_list_item_nested_in_it(
    unique_element_ids: bool,
):
    image, inner, outer_continuation = elements = partition_html(
        text=(
            '<ul data-page-number="1"><li><ul><li><img src="https://example.com/icon.png" alt="">'
            "<p>• Inner item.</p></li></ul><p>Outer continuation.</p></li></ul>"
        ),
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    assert inner.category == "ListItem"
    assert outer_continuation.metadata.parent_id is None

    html = elements_to_html(elements)

    inner_li = next(
        li for li in BeautifulSoup(html, "html.parser").find_all("li") if "Inner" in li.text
    )
    assert "Outer continuation." not in inner_li.text
    assert "Outer continuation." in html


@pytest.mark.parametrize(
    "nested_list",
    [
        "<dl><dt>• Inner term.</dt><dd>Definition.</dd></dl>",
        "<dl><dt><p>• Inner term.</p></dt></dl>",
        "<ul><p>• Inner term.</p></ul>",
    ],
)
@pytest.mark.parametrize("heading", ["", "<h1>Heading</h1>"])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_keeps_an_item_s_content_out_of_a_list_nested_in_it(
    unique_element_ids: bool, heading: str, nested_list: str
):
    elements = partition_html(
        text=(
            f'<div data-page-number="1">{heading}'
            f"<ul><li>{nested_list}<p>Outer continuation.</p></li></ul></div>"
        ),
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    heading_id = elements[0].id if heading else None
    term = next(e for e in elements if e.text == "Inner term.")
    outer_continuation = elements[-1]
    assert term.category == "ListItem"
    assert outer_continuation.text == "Outer continuation."
    assert outer_continuation.metadata.parent_id == heading_id

    html = elements_to_html(elements)

    term_li = next(
        li for li in BeautifulSoup(html, "html.parser").find_all("li") if "Inner term." in li.text
    )
    assert "Outer continuation." not in term_li.text
    assert "Outer continuation." in html


@pytest.mark.parametrize(
    "bulleted",
    [
        "<dl><dt>• Bulleted.</dt><dd><p>Definition.</p><ul><li>Nested item.</li></ul></dd></dl>",
        "<dl><dt>• Bulleted.</dt><dd>Definition.</dd></dl>",
        "<p>• Bulleted.</p>",
        "<p>• Bulleted.</p><ul><li><p>First.</p><p>More.</p></li></ul>",
    ],
)
@pytest.mark.parametrize("heading", ["", "<h1>Heading</h1>"])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_partition_html_does_not_nest_a_later_list_under_bulleted_text(
    unique_element_ids: bool, heading: str, bulleted: str
):
    elements = partition_html(
        text=(
            f'<div data-page-number="1">{heading}{bulleted}<ul><li>Unrelated item.</li></ul></div>'
        ),
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    heading_id = elements[0].id if heading else None
    bulleted_item = next(e for e in elements if e.text == "Bulleted.")
    unrelated = elements[-1]
    assert bulleted_item.category == unrelated.category == "ListItem"
    assert unrelated.text == "Unrelated item."
    assert unrelated.metadata.parent_id == heading_id
    assert [e.metadata.parent_id for e in elements if e.category == "ListItem"].count(
        bulleted_item.id
    ) == 0

    html = elements_to_html(elements)

    bulleted_li = next(
        li for li in BeautifulSoup(html, "html.parser").find_all("li") if "Bulleted." in li.text
    )
    assert "Unrelated item." not in bulleted_li.text
    assert "Unrelated item." in html


def test_partition_html_retains_the_section_of_a_heading_inside_a_list_item():
    item, continuation, heading, section_text = partition_html(
        text=(
            "<ul><li><p>First item.</p><p>Continuation.</p>"
            "<h2>Heading</h2><p>Section text.</p></li></ul>"
        ),
        languages=[""],
    )

    assert continuation.metadata.parent_id == item.id
    assert heading.category == "Title"
    assert heading.metadata.parent_id is None
    assert section_text.metadata.parent_id == heading.id


def test_a_list_item_child_on_a_later_page_is_kept_when_exporting_to_html():
    elements = partition_html(
        text=(
            '<ul><li data-page-number="1"><p>Item on page one.</p>'
            '<p data-page-number="2">Child on page two.</p>'
            '<table data-page-number="2"><tr><td>Table on page two</td></tr></table>'
            "</li></ul>"
        ),
        languages=[""],
    )
    assert [e.metadata.parent_id for e in elements[1:]] == [elements[0].id] * 2

    soup = BeautifulSoup(elements_to_html(elements), "html.parser")

    page_one, page_two = soup.find_all("div", attrs={"data-page_number": True})
    assert "Item on page one." in page_one.text
    assert "Child on page two." in page_two.text
    assert "Table on page two" in page_two.text


def test_a_list_item_child_on_the_same_page_is_exported_inside_its_list_item():
    elements = partition_html(
        text=(
            '<ul><li data-page-number="1"><p>First item.</p><p>Continuation.</p></li>'
            "<li>Second item.</li></ul>"
        ),
        languages=[""],
    )

    html = elements_to_html(elements, no_group_by_page=True)

    item = next(
        li for li in BeautifulSoup(html, "html.parser").find_all("li") if "First" in li.text
    )
    assert "Continuation." in item.text
    assert "Second item." not in item.text


@pytest.mark.parametrize("include_orig_elements", [True, False])
@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_a_list_item_table_passed_through_chunking_has_no_dangling_parent_id(
    unique_element_ids: bool, include_orig_elements: bool
):
    def partition():
        return partition_html(
            text=(
                "<ul><li><p>First item.</p><table><tr><td>cell text</td></tr></table>"
                "<p>Continuation.</p></li></ul>"
            ),
            chunking_strategy="basic",
            skip_table_chunking=True,
            unique_element_ids=unique_element_ids,
            include_orig_elements=include_orig_elements,
            languages=[""],
        )

    chunks = partition()

    table = next(c for c in chunks if isinstance(c, Table))
    assert table.metadata.parent_id is None
    assert "cell text" in elements_to_html(chunks, no_group_by_page=True)
    assert_round_trips_through_JSON(chunks)
    if not unique_element_ids:
        assert [c.id for c in partition()] == [c.id for c in chunks]


@pytest.mark.parametrize("unique_element_ids", [True, False])
def test_list_item_links_resolve_within_the_orig_elements_of_chunks(unique_element_ids: bool):
    chunks = partition_html(
        text="<ul><li><p>First item.</p><table><tr><td>cell</td></tr></table></li></ul>",
        chunking_strategy="basic",
        include_orig_elements=True,
        unique_element_ids=unique_element_ids,
        languages=[""],
    )

    item = chunks[0].metadata.orig_elements[0]
    table = chunks[1].metadata.orig_elements[0]
    assert isinstance(item, ListItem)
    assert isinstance(table, Table)
    assert table.metadata.parent_id == item.id


# -- .metadata.emphasis --------------------------------------------------------------------------


def test_partition_html_grabs_emphasized_texts():
    elements = partition_html(
        text=(
            "<html>\n"
            "  <p>Hello there I am a very <strong>important</strong> text!</p>\n"
            "  <p>Here is a <span>list</span> of <b>my <i>favorite</i> things</b></p>\n"
            "  <ul>\n"
            "    <li><em>Parrots</em></li>\n"
            "    <li>Dogs</li>\n"
            "  </ul>\n"
            "  <span>A lone span text!</span>\n"
            "</html>\n"
        )
    )
    e = elements[0]
    assert e == NarrativeText("Hello there I am a very important text!")
    assert e.metadata.emphasized_text_contents == ["important"]
    assert e.metadata.emphasized_text_tags == ["b"]
    e = elements[1]
    assert e == NarrativeText("Here is a list of my favorite things")
    assert e.metadata.emphasized_text_contents == ["my", "favorite", "things"]
    assert e.metadata.emphasized_text_tags == ["b", "bi", "b"]
    e = elements[2]
    assert e == ListItem("Parrots")
    assert e.metadata.emphasized_text_contents == ["Parrots"]
    assert e.metadata.emphasized_text_tags == ["i"]
    e = elements[3]
    assert e == ListItem("Dogs")
    assert e.metadata.emphasized_text_contents is None
    assert e.metadata.emphasized_text_tags is None
    e = elements[4]
    assert e == Text("A lone span text!")
    assert e.metadata.emphasized_text_contents is None
    assert e.metadata.emphasized_text_tags is None


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_html_from_filename_uses_source_filename_for_metadata_by_default():
    elements = partition_html(example_doc_path("example-10k-1p.html"))

    assert len(elements) > 0
    assert all(e.metadata.filename == "example-10k-1p.html" for e in elements)
    assert all(e.metadata.file_directory == example_doc_path("") for e in elements)


def test_partition_html_from_filename_prefers_metadata_filename():
    elements = partition_html(example_doc_path("example-10k-1p.html"), metadata_filename="test")

    assert len(elements) > 0
    assert all(element.metadata.filename == "test" for element in elements)


def test_partition_html_from_file_prefers_metadata_filename():
    with open(example_doc_path("example-10k-1p.html"), "rb") as f:
        elements = partition_html(file=f, metadata_filename="test")

    assert len(elements) > 0
    assert all(e.metadata.filename == "test" for e in elements)


# -- .metadata.languages -------------------------------------------------------------------------


def test_partition_html_element_metadata_has_languages():
    elements = partition_html(example_doc_path("example-10k-1p.html"))
    assert elements[0].metadata.languages == ["eng"]


def test_partition_html_respects_detect_language_per_element():
    elements = partition_html(
        example_doc_path("language-docs/eng_spa_mult.html"), detect_language_per_element=True
    )

    assert [e.metadata.languages for e in elements] == [
        ["eng"],
        ["spa", "eng"],
        ["eng"],
        ["eng"],
        ["spa"],
    ]


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_html_from_filename_pulls_last_modified_from_filesystem(request: FixtureRequest):
    get_last_modified_date_ = function_mock(
        request,
        "unstructured.partition.html.partition.get_last_modified_date",
        return_value="2024-06-17T22:22:20",
    )
    file_path = example_doc_path("fake-html.html")

    elements = partition_html(file_path)

    get_last_modified_date_.assert_called_once_with(file_path)
    assert elements
    assert all(e.metadata.last_modified == "2024-06-17T22:22:20" for e in elements)


def test_partition_html_from_filename_prefers_metadata_last_modified():
    elements = partition_html(
        example_doc_path("fake-html.html"), metadata_last_modified="2023-07-05T09:24:28"
    )

    assert isinstance(elements[0], Title)
    assert all(e.metadata.last_modified == "2023-07-05T09:24:28" for e in elements)


# -- .metadata.link_texts and .link_urls ---------------------------------------------------------


def test_partition_html_grabs_links():
    html_text = (
        "<html>\n"
        '  <p>Hello there I am a <a href="/link">very important link!</a></p>\n'
        "  <p>Here is a list of my favorite things</p>\n"
        "  <ul>\n"
        '    <li><a href="https://en.wikipedia.org/wiki/Parrot">Parrots</a></li>\n'
        "    <li>Dogs</li>\n"
        "  </ul>\n"
        '  <a href="/loner">A lone link!</a>\n'
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    e = elements[0]
    assert e == NarrativeText("Hello there I am a very important link!")
    assert e.metadata.link_urls == ["/link"]
    assert e.metadata.link_texts == ["very important link!"]
    e = elements[1]
    assert e == NarrativeText("Here is a list of my favorite things")
    assert e.metadata.link_urls is None
    assert e.metadata.link_texts is None
    e = elements[2]
    assert e == ListItem("Parrots")
    assert e.metadata.link_urls == ["https://en.wikipedia.org/wiki/Parrot"]
    assert e.metadata.link_texts == ["Parrots"]
    e = elements[3]
    assert e == ListItem("Dogs")
    assert e.metadata.link_urls is None
    assert e.metadata.link_texts is None
    e = elements[4]
    assert e == Text("A lone link!")
    assert e.metadata.link_urls == ["/loner"]
    assert e.metadata.link_texts == ["A lone link!"]


def test_partition_html_links():
    html_text = (
        "<html>\n"
        '  <a href="/loner">A lone link!</a>\n'
        '  <p>Hello <a href="/link">link!</a></p>\n'
        '  <p>\n   Hello <a href="/link">link!</a></p>\n'
        '  <p><a href="/wiki/parrots">Parrots</a> and <a href="/wiki/dogs">Dogs</a></p>\n'
        "</html>\n"
    )

    elements = partition_html(text=html_text)

    e = elements[0]
    assert e.metadata.link_texts == ["A lone link!"]
    assert e.metadata.link_urls == ["/loner"]
    e = elements[1]
    assert e.metadata.link_texts == ["link!"]
    assert e.metadata.link_urls == ["/link"]
    e = elements[2]
    assert e.metadata.link_texts == ["link!"]
    assert e.metadata.link_urls == ["/link"]
    e = elements[3]
    assert e.metadata.link_texts == ["Parrots", "Dogs"]
    assert e.metadata.link_urls == ["/wiki/parrots", "/wiki/dogs"]


# -- .metadata.text_as_html ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("html_text", "expected_value"),
    [
        (
            "<table><tr><th>Header 1</th><th>Header 2</th></tr></table>",
            "<table><tr><th>Header 1</th><th>Header 2</th></tr></table>",
        ),
        (
            "<table>"
            "<tr><td>Dimensions</td><td>Weight</td></tr>"
            "<tr><td>4'-6\" x 1'</td><td>18 kg</td></tr>"
            "</table>",
            # ----------
            "<table>"
            "<tr><td>Dimensions</td><td>Weight</td></tr>"
            "<tr><td>4&#x27;-6&quot; x 1&#x27;</td><td>18 kg</td></tr>"
            "</table>",
        ),
    ],
)
def test_partition_html_applies_text_as_html_metadata_for_tables(
    html_text: str, expected_value: str
):
    elements = partition_html(text=html_text)

    assert len(elements) == 1
    assert elements[0].metadata.text_as_html == expected_value


def test_partition_html_reconstructs_wrapped_repeated_headers_without_duplication():
    html_text = (
        "<table><thead><tr><th>foo \nbar</th></tr></thead><tbody>"
        + "".join(f"<tr><td>body row {i} with enough text to split</td></tr>" for i in range(6))
        + "</tbody></table>"
    )

    chunks = partition_html(
        text=html_text,
        chunking_strategy="by_title",
        max_characters=60,
        combine_text_under_n_chars=0,
    )
    [table] = reconstruct_table_from_chunks(chunks)

    assert table.text.count("foo bar") == 1
    assert table.metadata.text_as_html is not None
    assert " ".join(etree.HTML(table.metadata.text_as_html).itertext()).split().count("foo") == 1


# -- .metadata.url -------------------------------------------------------------------------------


def test_partition_html_from_url_adds_url_to_metadata(safe_get_: Mock):
    safe_get_.return_value = FakeResponse(
        text=example_doc_text("example-10k-1p.html"),
        status_code=200,
        headers={"Content-Type": "text/html"},
    )

    elements = partition_html(url="https://trusttheforceluke.com")

    safe_get_.assert_called_once_with("https://trusttheforceluke.com", headers={}, verify=True)
    assert len(elements) > 0
    assert all(e.metadata.url == "https://trusttheforceluke.com" for e in elements)


# ================================================================================================
# SERIALIZATION BEHAVIORS
# ================================================================================================


def test_partition_html_round_trips_through_json():
    elements = partition_html(example_doc_path("example-10k-1p.html"))
    assert_round_trips_through_JSON(elements)


# ================================================================================================
# MODULE-LEVEL FIXTURES
# ================================================================================================

EXPECTED_OUTPUT_LANGUAGE_DE = [
    Title(text="Jahresabschluss zum Geschäftsjahr vom 01.01.2020 bis zum 31.12.2020"),
]


class FakeResponse:
    def __init__(self, text: str, status_code: int, headers: dict[str, str] = {}):
        self.text = text
        self.content = text.encode("utf-8")
        self.status_code = status_code
        self.ok = status_code < 300
        self.headers = headers


@pytest.fixture
def opts_args() -> dict[str, Any]:
    """All default arguments for `HtmlPartitionerOptions`.

    Individual argument values can be changed to suit each test. Makes construction of opts more
    compact for testing purposes.
    """
    return {
        "file": None,
        "file_path": None,
        "text": None,
        "encoding": None,
        "url": None,
        "headers": {},
        "ssl_verify": True,
        "skip_headers_and_footers": False,
        "detection_origin": None,
    }


class PageServer:
    """What the `page_server` fixture serves, as `text/html` without a charset."""

    body: bytes = b""
    url: str = ""


@pytest.fixture
def page_server(monkeypatch: pytest.MonkeyPatch):
    """An HTTP server on this machine that answers each GET with `PageServer.body`."""
    page = PageServer()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page.body)))
            self.end_headers()
            self.wfile.write(page.body)

        def log_message(self, format: str, *args: Any):
            pass

    monkeypatch.setenv("UNSTRUCTURED_ALLOW_PRIVATE_URL", "1")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    page.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def safe_get_(request: pytest.FixtureRequest):
    return function_mock(request, "unstructured.partition.html.partition.safe_get")


# ================================================================================================
# ISOLATED UNIT TESTS
# ================================================================================================
# These test components used by `partition_html()` in isolation such that all edge cases can be
# exercised.
# ================================================================================================


class DescribeHtmlPartitionerOptions:
    """Unit-test suite for `unstructured.partition.html.partition.HtmlPartitionerOptions`."""

    # -- .detection_origin -----------------------

    @pytest.mark.parametrize("detection_origin", ["html", None])
    def it_knows_the_caller_provided_detection_origin(
        self, detection_origin: str | None, opts_args: dict[str, Any]
    ):
        opts_args["detection_origin"] = detection_origin
        opts = HtmlPartitionerOptions(**opts_args)

        assert opts.detection_origin == detection_origin

    # -- .html_text ------------------------------

    def it_gets_the_HTML_from_the_file_path_when_one_is_provided(self, opts_args: dict[str, Any]):
        file_path = example_doc_path("example-10k-1p.html")
        opts_args["file_path"] = file_path
        opts = HtmlPartitionerOptions(**opts_args)

        html_text = opts.html_text

        assert isinstance(html_text, str)
        assert html_text == read_txt_file(file_path)[1]

    def and_it_gets_the_HTML_from_the_file_like_object_when_one_is_provided(
        self, opts_args: dict[str, Any]
    ):
        file_path = example_doc_path("example-10k-1p.html")
        with open(file_path, "rb") as f:
            file = io.BytesIO(f.read())
        opts_args["file"] = file
        opts = HtmlPartitionerOptions(**opts_args)

        html_text = opts.html_text

        assert isinstance(html_text, str)
        assert html_text == read_txt_file(file_path)[1]

    def and_it_uses_the_HTML_in_the_text_argument_when_that_is_provided(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = "<html><body><p>Hello World!</p></body></html>"
        opts = HtmlPartitionerOptions(**opts_args)

        assert opts.html_text == "<html><body><p>Hello World!</p></body></html>"

    def and_it_gets_the_HTML_from_the_url_when_one_is_provided(
        self, safe_get_: Mock, opts_args: dict[str, Any]
    ):
        safe_get_.return_value = FakeResponse(
            text="<html><body><p>I just flew over the internet!</p></body></html>",
            status_code=200,
            headers={"Content-Type": "text/html"},
        )
        opts_args["url"] = "https://insta.tweet.face.org"
        opts = HtmlPartitionerOptions(**opts_args)

        assert opts.html_text == "<html><body><p>I just flew over the internet!</p></body></html>"

    def but_it_raises_when_no_path_or_file_or_text_or_url_was_provided(
        self, opts_args: dict[str, Any]
    ):
        opts = HtmlPartitionerOptions(**opts_args)

        with pytest.raises(ValueError, match="Exactly one of filename, file, text, or url must be"):
            opts.html_text

    # -- .last_modified --------------------------

    def it_gets_last_modified_from_the_filesystem_when_file_path_is_provided(
        self, opts_args: dict[str, Any], get_last_modified_date_: Mock
    ):
        opts_args["file_path"] = "a/b/document.html"
        get_last_modified_date_.return_value = "2024-04-02T20:32:35"
        opts = HtmlPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        get_last_modified_date_.assert_called_once_with("a/b/document.html")
        assert last_modified == "2024-04-02T20:32:35"

    def but_it_falls_back_to_None_for_the_last_modified_date_when_no_file_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        file = io.BytesIO(b"abcdefg")
        opts_args["file"] = file
        opts = HtmlPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        assert last_modified is None

    # -- .skip_headers_and_footers ---------------

    @pytest.mark.parametrize("skip_headers_and_footers", [True, False])
    def it_knows_the_caller_provided_skip_headers_and_footers_setting(
        self, skip_headers_and_footers: bool, opts_args: dict[str, Any]
    ):
        opts_args["skip_headers_and_footers"] = skip_headers_and_footers
        opts = HtmlPartitionerOptions(**opts_args)

        assert opts.skip_headers_and_footers is skip_headers_and_footers

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest) -> Mock:
        return function_mock(
            request, "unstructured.partition.html.partition.get_last_modified_date"
        )


class Describe_HtmlPartitioner:
    """Unit-test suite for `unstructured.partition.html.partition._HtmlPartitioner`."""

    # -- ._main ----------------------------------

    def it_can_find_the_main_element_in_the_document(self, opts_args: dict[str, Any]):
        opts_args["text"] = (
            "<body>\n"
            "  <header></header>\n"
            "  <p>Lots preamble stuff yada yada yada</p>\n"
            "  <main>\n"
            "    <h2>A Wonderful Section!</h2>\n"
            "    <p>Look at this amazing section!</p>\n"
            "  </main>\n"
            "</body>\n"
        )
        opts = HtmlPartitionerOptions(**opts_args)

        partitioner = _HtmlPartitioner(opts)

        assert partitioner._main.tag == "main"

    def and_it_falls_back_to_the_body_when_there_is_no_main(self, opts_args: dict[str, Any]):
        """And there is always a <body>, the parser adds one if there's not one in the HTML."""
        opts_args["text"] = (
            "<body>\n"
            "  <header></header>\n"
            "  <p>Lots preamble stuff yada yada yada</p>\n"
            "  <h2>A Wonderful Section!</h2>\n"
            "  <p>Look at this amazing section!</p>\n"
            "</body>\n"
        )
        opts = HtmlPartitionerOptions(**opts_args)

        partitioner = _HtmlPartitioner(opts)

        assert partitioner._main.tag == "body"

    def and_it_falls_back_to_the_body_when_main_has_no_extractable_content(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = (
            "<body>\n  <main></main>\n  <p>Body content beside an empty main.</p>\n</body>\n"
        )
        opts = HtmlPartitionerOptions(**opts_args)

        partitioner = _HtmlPartitioner(opts)

        assert partitioner._main.tag == "body"

    def and_it_falls_back_to_the_body_when_main_holds_only_nav(self, opts_args: dict[str, Any]):
        opts_args["text"] = (
            "<body>\n"
            "  <main><nav>Home About</nav></main>\n"
            "  <p>Body content beside a nav-only main.</p>\n"
            "</body>\n"
        )
        opts = HtmlPartitionerOptions(**opts_args)

        partitioner = _HtmlPartitioner(opts)

        assert partitioner._main.tag == "body"

    # -- ElementCls selection behaviors -----------------

    def it_produces_a_Text_element_when_the_tag_contents_are_not_narrative_or_a_title(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = "<p>NO PARTICULAR TYPE.</p>"
        opts = HtmlPartitionerOptions(**opts_args)

        (element,) = list(_HtmlPartitioner.iter_elements(opts))

        assert element == Text("NO PARTICULAR TYPE.")

    def it_produces_a_ListItem_element_when_the_tag_contains_are_preceded_by_a_bullet_character(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = "<p>● An excellent point!</p>"
        opts = HtmlPartitionerOptions(**opts_args)

        (element,) = list(_HtmlPartitioner.iter_elements(opts))

        assert element == ListItem("An excellent point!")

    def but_not_when_the_tag_contains_only_a_bullet_character_and_no_text(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = "<p>●</p>"
        opts = HtmlPartitionerOptions(**opts_args)

        assert list(_HtmlPartitioner.iter_elements(opts)) == []

    def it_produces_no_element_when_the_tag_has_no_content(self, opts_args: dict[str, Any]):
        opts_args["text"] = "<p></p>"
        opts = HtmlPartitionerOptions(**opts_args)

        assert list(_HtmlPartitioner.iter_elements(opts)) == []

    def and_it_produces_no_element_when_the_tag_contains_only_a_stub(
        self, opts_args: dict[str, Any]
    ):
        opts_args["text"] = "<p>$</p>"
        opts = HtmlPartitionerOptions(**opts_args)

        assert list(_HtmlPartitioner.iter_elements(opts)) == []


@pytest.mark.parametrize(
    ("test_case", "content"),
    [
        ("empty_file", ""),
        ("empty_bytes", b""),
        ("whitespace_only", "   \n\t  \n  "),
    ],
)
def test_partition_html_with_empty_content_raises_error(test_case, content):
    """Test that partitioning empty/whitespace-only HTML content won't
    raise TypeError: Invalid input object: NoneType.

    This reproduces the production error where lxml.etree.strip_elements is called with None
    when the HTML content is empty, causing etree.fromstring to return None.

    Args:
        test_case: Description of the test scenario
        content: The content to test (empty string, empty bytes, or whitespace)
    """
    if test_case == "empty_bytes":
        # Create a file-like object with empty content
        empty_file = io.BytesIO(content)
        partition_html(file=empty_file)
    else:
        # Create a temporary file with the given content
        with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False) as f:
            f.write(content)
            f.flush()
            temp_filename = f.name

        try:
            elements = partition_html(filename=temp_filename)
            assert len(elements) == 0
        finally:
            os.unlink(temp_filename)


# ================================================================================================
# PAGE NUMBER FROM data-page-number ATTRIBUTE
# ================================================================================================


def test_partition_html_assigns_page_number_from_data_page_number_attribute():
    html_text = (
        "<html><body>"
        '  <div data-page-number="1">'
        "    <p>First page content.</p>"
        "    <table><tr><td>Table on page 1</td></tr></table>"
        "  </div>"
        '  <div data-page-number="2">'
        "    <p>Second page content.</p>"
        "  </div>"
        "</body></html>"
    )
    elements = partition_html(text=html_text)

    page_1_elements = [e for e in elements if e.metadata.page_number == 1]
    page_2_elements = [e for e in elements if e.metadata.page_number == 2]

    assert len(page_1_elements) == 2
    assert any(isinstance(e, Table) for e in page_1_elements)
    assert len(page_2_elements) == 1
    assert page_2_elements[0].text == "Second page content."


def test_partition_html_leaves_page_number_None_when_not_present():
    html_text = "<html><body><p>No page markup.</p></body></html>"
    elements = partition_html(text=html_text)
    assert all(e.metadata.page_number is None for e in elements)


@pytest.mark.parametrize(
    "encoding",
    [
        "application/x-tex",
        "TeX",
        "tex",
        "TEX",
        "latex",
        "application/x-latex",
    ],
)
def test_partition_html_preserves_tex_math_annotations(encoding: str):
    html = f"""
    <html>
      <body>
        <p>
          The value is
          <math>
            <semantics>
              <mrow>
                <msup>
                  <mi>x</mi>
                  <mn>2</mn>
                </msup>
              </mrow>
              <annotation encoding="{encoding}">x^{{2}}</annotation>
            </semantics>
          </math>
          units.
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == "The value is x^{2} units."


def test_partition_html_uses_math_alttext_when_tex_annotation_is_absent():
    html = r"""
    <html>
      <body>
        <p>
          The value is
          <math alttext="\sqrt{2}">
            <mrow>
              <msqrt>
                <mn>2</mn>
              </msqrt>
            </mrow>
          </math>
          approximately.
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == r"The value is \sqrt{2} approximately."


def test_partition_html_prefers_tex_annotation_over_math_alttext():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math alttext="preferred alttext">
            <semantics>
              <mrow>
                <mi>x</mi>
              </mrow>
              <annotation encoding="application/x-tex">x^{2}</annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == r"Value: x^{2}"


@pytest.mark.parametrize(
    "math_contents",
    [
        # -- the semantics node only describes the first part of the root expression --
        """
        <semantics>
          <mi>x</mi>
          <annotation encoding="tex">x</annotation>
        </semantics>
        <mo>+</mo>
        <mi>y</mi>
        """,
        # -- the semantics node only describes the last part of the root expression --
        """
        <mi>x</mi>
        <mo>+</mo>
        <semantics>
          <mi>y</mi>
          <annotation encoding="tex">y</annotation>
        </semantics>
        """,
        # -- multiple semantics children cannot each represent the complete root expression --
        """
        <semantics>
          <mi>x</mi>
          <annotation encoding="tex">x</annotation>
        </semantics>
        <semantics>
          <mi>y</mi>
          <annotation encoding="tex">y</annotation>
        </semantics>
        """,
    ],
)
def test_partition_html_uses_math_alttext_when_semantics_does_not_cover_root_expression(
    math_contents: str,
):
    html = f"""
    <html>
      <body>
        <p>
          Value:
          <math alttext="x+y">
            {math_contents}
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Value: x+y"]


@pytest.mark.parametrize(
    ("before_semantics", "after_semantics"),
    [("x+", ""), ("", "+y")],
)
def test_partition_html_uses_math_alttext_when_semantics_has_root_text_outside_it(
    before_semantics: str, after_semantics: str
):
    html = f"""
    <html>
      <body>
        <p>
          Value:
          <math alttext="x+y">{before_semantics}<semantics>
            <mi>x</mi>
            <annotation encoding="tex">x</annotation>
          </semantics>{after_semantics}</math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Value: x+y"]


def test_partition_html_falls_back_to_math_alttext_when_tex_annotation_is_empty():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math alttext="x^{2}">
            <semantics>
              <mrow>
                <mi>x</mi>
              </mrow>
              <annotation encoding="application/x-tex">   </annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == r"Value: x^{2}"


def test_partition_html_preserves_text_after_math_element():
    html = r"""
    <html>
      <body>
        <p>Before <math alttext="x^{2}"></math> after the equation.</p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == r"Before x^{2} after the equation."


def test_partition_html_preserves_multiple_inline_math_elements():
    html = r"""
    <html>
      <body>
        <p>
          Complexity decreases from
          <math alttext="O(n^2)"></math>
          to
          <math alttext="O(n^2/r)"></math>.
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == "Complexity decreases from O(n^2) to O(n^2/r)."


def test_partition_html_ignores_unrecognized_math_annotation_encoding():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math alttext="x^{2}">
            <semantics>
              <annotation encoding="application/x-some-proprietary-format">
                garbage
              </annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert len(elements) == 1
    assert elements[0].text == r"Value: x^{2}"


def test_partition_html_uses_outer_math_annotation_not_nested_semantics_annotation():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math>
            <semantics>
              <mrow>
                <math>
                  <semantics>
                    <mi>x</mi>
                    <annotation encoding="tex">INNER</annotation>
                  </semantics>
                </math>
              </mrow>
              <annotation encoding="tex">OUTER</annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Value: OUTER"]


def test_partition_html_skips_empty_math_annotation_and_uses_later_supported_annotation():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math>
            <semantics>
              <mi>x</mi>
              <annotation encoding="application/x-tex">   </annotation>
              <annotation encoding="tex">x^{2}</annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == [r"Value: x^{2}"]


@pytest.mark.parametrize(
    ("lower_priority", "higher_priority"),
    [
        ("application/x-latex", "application/x-tex"),
        ("tex", "  Application/X-TeX  "),
        ("tex", "application/x-latex"),
        ("latex", "application/x-latex"),
        ("latex", "tex"),
    ],
)
def test_partition_html_prefers_higher_priority_tex_math_annotation_encoding(
    lower_priority: str,
    higher_priority: str,
):
    html = f"""
    <html>
      <body>
        <p>
          Value:
          <math>
            <semantics>
              <mi>x</mi>
              <annotation encoding="{lower_priority}">x_{{lower}}</annotation>
              <annotation encoding="{higher_priority}">x_{{higher}}</annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == [r"Value: x_{higher}"]


def test_partition_html_keeps_first_non_empty_annotation_for_same_tex_encoding():
    html = r"""
    <html>
      <body>
        <p>
          Value:
          <math>
            <semantics>
              <mi>x</mi>
              <annotation encoding="application/x-tex">   </annotation>
              <annotation encoding="tex">x_{fallback}</annotation>
              <annotation encoding="application/x-tex">x_{first}</annotation>
              <annotation encoding="application/x-tex">x_{second}</annotation>
            </semantics>
          </math>
        </p>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == [r"Value: x_{first}"]


@pytest.mark.parametrize("display", ["block", "BLOCK", "Block"])
def test_partition_html_emits_display_math_as_element_boundary(display: str):
    html = f"""
    <html>
      <body>
        <div>Before<math display="{display}" alttext="x=1"></math>After</div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before", "x=1", "After"]


def test_partition_html_keeps_adjacent_display_math_as_separate_elements():
    html = """
    <html>
      <body>
        <div>
          <math display="block" alttext="x=1"></math>
          <math display="block" alttext="y=2"></math>
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["x=1", "y=2"]


@pytest.mark.parametrize("display_attribute", ["", ' display="inline"'])
def test_partition_html_keeps_non_display_math_inline(display_attribute: str):
    html = (
        "<html><body><div>Before "
        f'<math{display_attribute} alttext="x=1"></math>'
        " After</div></body></html>"
    )

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before x=1 After"]


def test_partition_html_preserves_page_number_on_display_math():
    html = """
    <html>
      <body>
        <div data-page-number="7">
          Before
          <math display="block" alttext="x=1"></math>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before", "x=1", "After"]
    assert [element.metadata.page_number for element in elements] == [7, 7, 7]


def test_partition_html_preserves_katex_visual_fallback_in_table_cells():
    html = r"""
    <html>
      <body>
        <table>
          <tr>
            <td>
              <span class="katex">
                <span class="katex-mathml">
                  <math alttext="x^2"></math>
                </span>
                <span class="katex-html" aria-hidden="true">
                  <span class="base"><span>x</span><span>2</span></span>
                </span>
              </span>
            </td>
          </tr>
        </table>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert elements == [Table("x 2")]
    assert elements[0].metadata.text_as_html == "<table><tr><td>x 2</td></tr></table>"


def test_partition_html_does_not_duplicate_paired_katex_output():
    html = r"""
    <html>
      <body>
        <div>
          Before
          <span class="katex">
            <span class="katex-mathml">
              <math alttext="x^2">
                <semantics>
                  <msup><mi>x</mi><mn>2</mn></msup>
                  <annotation encoding="application/x-tex">x^2</annotation>
                </semantics>
              </math>
            </span>
            <span class="katex-html" aria-hidden="true">
              <span class="base"><span>x</span><span>2</span></span>
            </span>
          </span>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before x^2 After"]
    assert elements[0].text.count("x^2") == 1


def test_partition_html_keeps_katex_html_when_mathml_is_unusable():
    html = """
    <html>
      <body>
        <div>
          Before
          <span class="katex">
            <span class="katex-mathml">
              <math>
                <semantics><mi>x</mi></semantics>
              </math>
            </span>
            <span class="katex-html" aria-hidden="true">
              <span class="base"><span>x</span><span>2</span></span>
            </span>
          </span>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before x2 After"]


def test_partition_html_keeps_katex_html_only_output():
    html = """
    <html>
      <body>
        <div>
          Before
          <span class="katex">
            <span class="katex-html" aria-hidden="true">
              <span class="base"><span>x</span><span>2</span></span>
            </span>
          </span>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before x2 After"]


def test_partition_html_keeps_katex_mathml_only_output():
    html = r"""
    <html>
      <body>
        <div>
          Before
          <span class="katex">
            <span class="katex-mathml">
              <math alttext="x^2">
                <semantics>
                  <msup><mi>x</mi><mn>2</mn></msup>
                  <annotation encoding="application/x-tex">x^2</annotation>
                </semantics>
              </math>
            </span>
          </span>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before x^2 After"]


def test_partition_html_keeps_two_separate_identical_katex_equations():
    html = """
    <html>
      <body>
        <div>
          Before
          <span class="katex">
            <span class="katex-mathml"><math alttext="2"></math></span>
            <span class="katex-html" aria-hidden="true"><span>2</span></span>
          </span>
          and
          <span class="katex">
            <span class="katex-mathml"><math alttext="2"></math></span>
            <span class="katex-html" aria-hidden="true"><span>2</span></span>
          </span>
          After
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["Before 2 and 2 After"]
    assert elements[0].text.count("2") == 2


def test_partition_html_preserves_page_number_on_span_wrapped_katex_display_math():
    html = r"""
    <html>
      <body>
        <div data-page-number="7">
          <span class="katex">
            <span class="katex-mathml">
              <math display="block" alttext="x=1"></math>
            </span>
            <span class="katex-html" aria-hidden="true">
              <span class="base"><span>x</span><span>=</span><span>1</span></span>
            </span>
          </span>
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    assert [element.text for element in elements] == ["x=1"]
    assert [element.metadata.page_number for element in elements] == [7]


def test_partition_html_preserves_span_wrapped_katex_display_math_in_page_grouped_html():
    html = r"""
    <html>
      <body>
        <div data-page-number="7">
          <span class="katex">
            <span class="katex-mathml">
              <math display="block" alttext="x=1"></math>
            </span>
            <span class="katex-html" aria-hidden="true">
              <span class="base"><span>x</span><span>=</span><span>1</span></span>
            </span>
          </span>
        </div>
      </body>
    </html>
    """

    elements = partition_html(text=html)

    html_output = elements_to_html(elements, no_group_by_page=False)

    assert "x=1" in html_output


# -- definition lists (`<dl>`) --------------------------------------------------------------------


def test_partition_html_extracts_definition_list_terms_and_definitions():
    """`<dl>`, `<dt>` and `<dd>` were `RemovedBlock`, so a glossary vanished without an error."""
    html_text = (
        "<html><body><h2>Glossary</h2><dl>"
        "<dt>Shard</dt><dd>A horizontal partition of a table stored on its own server.</dd>"
        "<dt>Replica</dt><dd>A read-only copy of a shard.</dd>"
        "</dl></body></html>"
    )

    elements = partition_html(text=html_text)

    assert [(type(e).__name__, e.text, e.metadata.category_depth) for e in elements] == [
        ("Title", "Glossary", 1),
        ("Text", "Shard", None),
        ("ListItem", "A horizontal partition of a table stored on its own server.", 1),
        ("Text", "Replica", None),
        ("ListItem", "A read-only copy of a shard.", 1),
    ]


def test_partition_html_extracts_a_sphinx_style_api_reference():
    """Sphinx renders each documented object as a `<dl>`, so a whole API reference was dropped."""
    html_text = (
        '<html><body><h1>API reference</h1><dl class="py function">'
        '<dt class="sig sig-object py"><span class="sig-name">connect</span>'
        "(<em>host</em>, <em>port=5432</em>)</dt>"
        "<dd><p>Open a connection to the database server.</p>"
        '<dl class="field-list simple"><dt class="field-odd">Parameters</dt>'
        '<dd class="field-odd"><ul><li><p><strong>host</strong>: server hostname.</p></li>'
        "<li><p><strong>port</strong>: TCP port.</p></li></ul></dd>"
        '<dt class="field-even">Returns</dt>'
        '<dd class="field-even"><p>An open connection object.</p></dd></dl>'
        "</dd></dl></body></html>"
    )

    assert [e.text for e in partition_html(text=html_text)] == [
        "API reference",
        "connect(host, port=5432)",
        "Open a connection to the database server.",
        "Parameters",
        "host: server hostname.",
        "port: TCP port.",
        "Returns",
        "An open connection object.",
    ]


# -- disclosure widgets (`<details>`/`<summary>`) -------------------------------------------------


def test_partition_html_extracts_details_and_summary_content():
    """`<details>` and `<summary>` were mapped to `RemovedBlock`, so an accordion vanished.

    FAQ pages are commonly built this way, and every question and answer was dropped silently --
    the caller got a shorter element list, not an error. See #3919.
    """
    html_text = (
        "<html><body>"
        "<h1>Support FAQ</h1>"
        "<details><summary>Which Bluetooth profiles are supported?</summary>"
        "<p>Your device supports A2DP and HFP profiles.</p></details>"
        "<details open><summary>How do I pair my hearing aid?</summary>"
        "<p>Open settings and select Bluetooth.</p></details>"
        "</body></html>"
    )

    elements = partition_html(text=html_text)

    assert [(type(e).__name__, e.text) for e in elements] == [
        ("Title", "Support FAQ"),
        ("Title", "Which Bluetooth profiles are supported?"),
        ("NarrativeText", "Your device supports A2DP and HFP profiles."),
        ("Title", "How do I pair my hearing aid?"),
        ("NarrativeText", "Open settings and select Bluetooth."),
    ]


def test_partition_html_makes_a_summary_start_its_own_chunk_section():
    """The reason the element type matters: `chunk_by_title` opens a new section at a `Title`.

    Two unrelated Q&A pairs land in separate chunks instead of one blended chunk. Small sections
    are still merged under the default `combine_text_under_n_chars`, so that is disabled here to
    isolate the sectioning behaviour rather than the merging.
    """
    html_text = (
        "<html><body>"
        "<details><summary>First question?</summary><p>First answer.</p></details>"
        "<details><summary>Second question?</summary><p>Second answer.</p></details>"
        "</body></html>"
    )

    chunks = chunk_by_title(
        partition_html(text=html_text), max_characters=200, combine_text_under_n_chars=0
    )

    assert [c.text for c in chunks] == [
        "First question?\n\nFirst answer.",
        "Second question?\n\nSecond answer.",
    ]


def test_partition_html_extracts_a_details_block_that_has_no_summary():
    html_text = "<html><body><details><p>Just the body.</p></details></body></html>"

    assert [e.text for e in partition_html(text=html_text)] == ["Just the body."]


def test_partition_html_extracts_nested_details_blocks():
    html_text = (
        "<html><body><details><summary>Outer</summary>"
        "<details><summary>Inner</summary><p>Innermost body.</p></details>"
        "</details></body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        ("Title", "Outer"),
        ("Title", "Inner"),
        ("Text", "Innermost body."),
    ]


@pytest.mark.parametrize(
    "label",
    [
        '<img src="/chevron.svg" alt="">Second question?',
        '<h3><img src="/chevron.svg" alt="">Second question?</h3>',
    ],
)
def test_partition_html_keeps_a_summary_a_title_after_a_leading_image(label: str):
    """An expand/collapse icon before the label must not demote the label to `Text`.

    Otherwise `chunk_by_title()` sees no boundary and merges the second entry into the first.
    """
    html_text = (
        "<html><body>"
        "<details><summary>First question?</summary><p>First answer.</p></details>"
        f"<details><summary>{label}</summary>"
        "<p>Second answer.</p></details>"
        "</body></html>"
    )

    elements = partition_html(text=html_text)

    assert [(type(e).__name__, e.text) for e in elements] == [
        ("Title", "First question?"),
        ("Text", "First answer."),
        ("Image", ""),
        ("Title", "Second question?"),
        ("Text", "Second answer."),
    ]
    chunks = chunk_by_title(elements, max_characters=200, combine_text_under_n_chars=0)
    assert [c.text for c in chunks] == [
        "First question?\n\nFirst answer.",
        "Second question?\n\nSecond answer.",
    ]


@pytest.mark.parametrize("unique_element_ids", [True, False])
@pytest.mark.parametrize(
    "label",
    [
        'How do I <img src="/help.svg" alt="Help">reset my password?',
        '<h3>How do I <img src="/help.svg" alt="Help">reset my password?</h3>',
        'How <b>do <img src="/help.svg" alt="Help">I</b> reset my password?',
    ],
)
def test_partition_html_keeps_a_summary_label_together_across_an_image(
    label: str, unique_element_ids: bool
):
    elements = partition_html(
        text=(
            f"<html><body><details><summary>{label}</summary><p>Use the reset link.</p></details>"
            "<details><summary>Second question?</summary>"
            "<p>The second answer is here.</p></details></body></html>"
        ),
        unique_element_ids=unique_element_ids,
    )

    assert [(type(e), e.text) for e in elements] == [
        (Title, "How do I reset my password?"),
        (Image, "Help"),
        (NarrativeText, "Use the reset link."),
        (Title, "Second question?"),
        (NarrativeText, "The second answer is here."),
    ]
    question, image, answer, question_2, answer_2 = elements
    assert question.metadata.parent_id is None
    assert image.metadata.parent_id == question.id
    assert answer.metadata.parent_id == question.id
    assert question_2.metadata.parent_id is None
    assert answer_2.metadata.parent_id == question_2.id
    assert image.metadata.image_url == "/help.svg"

    chunks = chunk_by_title(elements, combine_text_under_n_chars=0)
    assert len(chunks) == 2
    assert chunks[0].text.startswith("How do I reset my password?")


def test_partition_html_keeps_annotations_on_both_sides_of_an_image_in_a_summary():
    title, image, _ = partition_html(
        text=(
            '<html><body><details><summary>Open <a href="/a">settings</a>'
            '<img src="/gear.svg" alt="Gear"> then <b>reset</b> <a href="/b">it</a></summary>'
            "<p>Use the reset link.</p></details></body></html>"
        )
    )

    assert title.text == "Open settings then reset it"
    assert title.metadata.link_texts == ["settings", "it"]
    assert title.metadata.link_urls == ["/a", "/b"]
    assert title.metadata.emphasized_text_contents == ["reset"]
    assert image.text == "Gear"


@pytest.mark.parametrize("wrapper", ["p", "div"])
def test_partition_html_keeps_a_block_wrapped_summary_a_title(wrapper: str):
    html_text = (
        f"<html><body><details><summary><{wrapper}>Wrapped question?</{wrapper}></summary>"
        "<p>Answer.</p></details></body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        ("Title", "Wrapped question?"),
        ("Text", "Answer."),
    ]


def test_partition_html_does_not_repeat_a_heading_nested_in_a_summary():
    html_text = (
        "<html><body><details><summary><h3>Heading question?</h3></summary>"
        "<p>Answer.</p></details></body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        ("Title", "Heading question?"),
        ("Text", "Answer."),
    ]


def test_partition_html_keeps_text_after_a_summary_out_of_its_title():
    html_text = (
        "<html><body><details><summary>Label</summary>Loose body text that follows"
        "<p>Body paragraph.</p></details></body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        ("Title", "Label"),
        ("NarrativeText", "Loose body text that follows"),
        ("Text", "Body paragraph."),
    ]


@pytest.mark.parametrize(
    "label",
    [
        '<img src="/i.svg" alt=""><div>{}</div>',
        '<h3><img src="/i.svg" alt="">{}</h3>',
    ],
)
def test_partition_html_keeps_annotations_and_page_number_on_a_summary_title(label: str):
    question = 'How do I <b>reset</b> my <a href="/reset">password</a>?'
    html_text = (
        f'<html><body><details data-page-number="3"><summary>{label.format(question)}</summary>'
        "<p>Use the link.</p></details></body></html>"
    )

    title = next(e for e in partition_html(text=html_text) if e.text.startswith("How do I"))

    assert isinstance(title, Title)
    assert title.text == "How do I reset my password?"
    assert title.metadata.emphasized_text_contents == ["reset"]
    assert title.metadata.emphasized_text_tags == ["b"]
    assert title.metadata.link_texts == ["password"]
    assert title.metadata.link_urls == ["/reset"]
    assert title.metadata.page_number == 3


def test_partition_html_nests_a_summary_under_the_heading_before_it():
    html_text = (
        "<html><body><h2>FAQ</h2>"
        "<details><summary>Which profiles are supported?</summary>"
        "<p>Your device supports A2DP and HFP profiles.</p></details>"
        "<h2>Shipping</h2><p>Orders ship within two business days.</p></body></html>"
    )

    faq, question, answer, shipping, shipping_text = partition_html(text=html_text)

    assert question.text == "Which profiles are supported?"
    assert question.metadata.parent_id == faq.id
    assert answer.metadata.parent_id == question.id
    # -- the next heading of the same level is not swallowed by the summary --
    assert shipping.metadata.parent_id is None
    assert shipping_text.metadata.parent_id == shipping.id
    assert [e.metadata.category_depth for e in (faq, question, shipping)] == [1, 6, 1]


def test_partition_html_nests_a_nested_details_summary_under_its_parent_summary():
    html_text = (
        "<html><body><details><summary>Outer question?</summary>"
        "<p>The outer answer goes here.</p>"
        "<details><summary>Inner question?</summary><p>The inner answer goes here.</p></details>"
        "</details></body></html>"
    )

    outer, outer_answer, inner, inner_answer = partition_html(text=html_text)

    assert outer.metadata.parent_id is None
    assert outer_answer.metadata.parent_id == outer.id
    assert inner.metadata.parent_id == outer.id
    assert inner_answer.metadata.parent_id == inner.id
    assert [outer.metadata.category_depth, inner.metadata.category_depth] == [6, 7]


@pytest.mark.parametrize("unique_element_ids", [False, True])
def test_partition_html_keeps_the_heading_chain_across_a_summary_icon(unique_element_ids: bool):
    """The icon before a label is a child of the heading, so the heading stays the parent."""
    html_text = (
        "<html><body><h1>FAQ</h1>"
        '<details><summary><img src="/chevron.svg" alt="Expand">Question?</summary>'
        "<p>Answer.</p>"
        '<details><summary><img src="/chevron.svg" alt="Expand inner">Inner question?</summary>'
        "<p>Inner answer.</p></details></details>"
        "<h2>Shipping</h2><p>Orders ship within two business days.</p></body></html>"
    )

    elements = partition_html(text=html_text, unique_element_ids=unique_element_ids)

    by_id = {e.id: e for e in elements}
    parents = {
        e.text: by_id[e.metadata.parent_id].text if e.metadata.parent_id else None for e in elements
    }
    assert parents == {
        "FAQ": None,
        "Expand": "FAQ",
        "Question?": "FAQ",
        "Answer.": "Question?",
        "Expand inner": "Question?",
        "Inner question?": "Question?",
        "Inner answer.": "Inner question?",
        "Shipping": "FAQ",
        "Orders ship within two business days.": "Shipping",
    }


@pytest.mark.parametrize("unique_element_ids", [False, True])
def test_partition_html_exports_disclosure_content_and_later_pages_once(
    unique_element_ids: bool,
):
    """Text on a later page can have a summary on an earlier page as its parent."""
    html_text = (
        '<html><body><details data-page-number="1"><summary>Question?</summary>'
        "<p>Answer on page one.</p>"
        '<p data-page-number="2">Answer continued on page two.</p></details>'
        '<p data-page-number="2">Paragraph after the disclosure.</p></body></html>'
    )
    elements = partition_html(text=html_text, unique_element_ids=unique_element_ids)
    question = elements[0]
    assert [(e.text, e.metadata.page_number) for e in elements] == [
        ("Question?", 1),
        ("Answer on page one.", 1),
        ("Answer continued on page two.", 2),
        ("Paragraph after the disclosure.", 2),
    ]
    assert all(e.metadata.parent_id == question.id for e in elements[1:])
    before_export = [e.to_dict() for e in elements]

    for no_group_by_page in (False, True):
        soup = BeautifulSoup(
            elements_to_html(elements, no_group_by_page=no_group_by_page), "html.parser"
        )
        assert all(len(soup.find_all(id=e.id)) == 1 for e in elements)
        assert soup.find(id=elements[1].id).parent is soup.find(id=question.id).parent
    assert [e.to_dict() for e in elements] == before_export


def test_partition_html_places_a_wrapped_summary_label_like_a_plain_one():
    html_text = (
        "<html><body><h3>Billing</h3>"
        "<details><summary><p>Can I get a refund?</p></summary>"
        "<p>Refunds are issued within thirty days.</p></details></body></html>"
    )

    billing, question, answer = partition_html(text=html_text)

    assert question.text == "Can I get a refund?"
    assert question.metadata.category_depth == 6
    assert question.metadata.parent_id == billing.id
    assert answer.metadata.parent_id == question.id


# -- figures (`<figure>`) -------------------------------------------------------------------------


def test_partition_html_extracts_a_figure_image_and_its_caption():
    """`<figure>` was `RemovedBlock`, so the image and its `<figcaption>` were both dropped.

    Wikipedia wraps every thumbnail this way (#3606).
    """
    html_text = (
        "<html><body><p>Intro.</p>"
        '<figure typeof="mw:File/Thumb"><a href="/wiki/File:Tonnetz.svg">'
        '<img src="//upload.wikimedia.org/tonnetz.svg" alt="Tonnetz diagram"></a>'
        '<figcaption>The <a href="/wiki/Tonnetz">Tonnetz</a>, minor as upside-down major'
        "</figcaption></figure></body></html>"
    )

    elements = partition_html(text=html_text)

    assert [(type(e).__name__, e.text) for e in elements] == [
        ("Text", "Intro."),
        ("Image", "Tonnetz diagram"),
        ("FigureCaption", "The Tonnetz, minor as upside-down major"),
    ]
    assert elements[1].metadata.image_url == "//upload.wikimedia.org/tonnetz.svg"
    assert elements[2].metadata.link_texts == ["Tonnetz"]
    assert elements[2].metadata.link_urls == ["/wiki/Tonnetz"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<pre>x = 1</pre>", ("CodeSnippet", "x = 1")),
        ("<table><tr><td>Q1</td><td>10</td></tr></table>", ("Table", "Q1 10")),
    ],
)
def test_partition_html_keeps_non_image_figure_content_and_caption(
    content: str, expected: tuple[str, str]
):
    html_text = (
        f"<html><body><figure>{content}<figcaption>Caption text.</figcaption></figure>"
        "</body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        expected,
        ("FigureCaption", "Caption text."),
    ]


def test_partition_html_keeps_a_block_wrapped_figcaption_a_figure_caption():
    html_text = (
        '<html><body><figure><img src="/c.png" alt="C">'
        "<figcaption><p>Wrapped caption text.</p></figcaption></figure></body></html>"
    )

    assert [(type(e).__name__, e.text) for e in partition_html(text=html_text)] == [
        ("Image", "C"),
        ("FigureCaption", "Wrapped caption text."),
    ]


@pytest.mark.parametrize(
    ("figure_content", "ElementCls"),
    [('<img src="/diagram.png" alt="Pipeline diagram">', Image), ("<pre>x = 1</pre>", CodeSnippet)],
)
def test_partition_html_keeps_the_heading_as_parent_across_a_figure(
    figure_content: str, ElementCls: type[Element]
):
    html_text = (
        f"<html><body><h1>Section</h1><figure>{figure_content}"
        "<figcaption>Figure 1. The pipeline.</figcaption></figure>"
        "<p>The pipeline has three stages.</p>"
        "<h2>Subsection</h2><p>Each stage is described below.</p></body></html>"
    )

    section, content, caption, after, subsection, subsection_text = partition_html(text=html_text)

    assert isinstance(content, ElementCls)
    assert content.metadata.parent_id == section.id
    assert caption.metadata.parent_id == section.id
    assert after.metadata.parent_id == section.id
    assert subsection.metadata.parent_id == section.id
    assert subsection_text.metadata.parent_id == subsection.id


def test_partition_html_gives_figure_elements_their_own_page_number():
    html_text = (
        '<html><body><div data-page-number="7"><figure>'
        '<a href="/full.png"><img src="/thumb.png" alt="Thumbnail"></a>'
        '<figcaption><p data-page-number="8">A caption that sits on the next page.</p>'
        "</figcaption></figure></div></body></html>"
    )

    image, caption = partition_html(text=html_text)

    assert isinstance(image, Image)
    assert image.metadata.page_number == 7
    assert isinstance(caption, FigureCaption)
    assert caption.metadata.page_number == 8


def _parent_texts(elements: list[Element]) -> dict[str, str | None]:
    by_id = {e.id: e for e in elements}
    return {
        e.text: by_id[e.metadata.parent_id].text if e.metadata.parent_id else None for e in elements
    }


@pytest.mark.parametrize("unique_element_ids", [False, True])
@pytest.mark.parametrize("heading", ["", "<h1>Guide</h1>"])
# -- a figure inside phrasing is traversed before the item's own text becomes a `ListItem` --
@pytest.mark.parametrize("wrapper", ["{}", '<a href="/detail">{}</a>', "<b><span>{}</span></b>"])
def test_partition_html_keeps_a_figure_and_the_list_after_it_inside_their_list_item(
    wrapper: str, heading: str, unique_element_ids: bool
):
    """An image or caption ended the enclosing list item, so a nested list lost its parent."""
    figure = wrapper.format(
        '<figure><img src="/diagram.png" alt="Diagram"><pre>x = 1</pre>'
        "<table><tr><td>Metric</td><td>10</td></tr></table>"
        "<figcaption>Caption.</figcaption></figure>"
    )
    html_text = (
        f"<html><body>{heading}<ul><li>Outer step{figure}"
        "<ul><li>Inner step</li></ul></li><li>Outer sibling</li></ul>"
        "<p>Text after the list.</p></body></html>"
    )

    elements = partition_html(text=html_text, unique_element_ids=unique_element_ids)

    root = "Guide" if heading else None
    assert _parent_texts(elements) == {
        **({"Guide": None} if heading else {}),
        "Outer step": root,
        "Diagram": "Outer step",
        "x = 1": "Outer step",
        "Metric 10": "Outer step",
        "Caption.": "Outer step",
        "Inner step": "Outer step",
        "Outer sibling": root,
        "Text after the list.": root,
    }
    assert len(elements) == (9 if heading else 8)

    soup = BeautifulSoup(elements_to_html(elements, no_group_by_page=True), "html.parser")
    assert all(len(soup.find_all(id=e.id)) == 1 for e in elements)
    tags = {e.text: soup.find(id=e.id) for e in elements}
    for text in ("Diagram", "x = 1", "Metric 10", "Caption.", "Inner step"):
        assert tags[text].find_parent("li") is tags["Outer step"]
    assert tags["Outer sibling"].find_parent("li") is None
    assert tags["Text after the list."].find_parent("li") is None


@pytest.mark.parametrize(
    ("list_html", "figure_parent"),
    [
        # -- the figure belongs to the list item it is in --
        (
            "<ul><li>Outer step<ul><li>Inner step{figure}<ul><li>Deepest step</li></ul></li>"
            "<li>Inner sibling</li></ul></li><li>Outer sibling</li></ul>",
            "Inner step",
        ),
        # -- or to the nearest enclosing one when its own item has no text --
        (
            "<ul><li>Outer step<ul><li>{figure}</li><li>Inner sibling</li></ul></li></ul>",
            "Outer step",
        ),
        # -- a heading inside the list item takes over, as it does for the nested list --
        (
            "<ul><li>Outer step<h2>Subheading</h2>{figure}<ul><li>Inner step</li></ul></li></ul>",
            "Subheading",
        ),
    ],
)
@pytest.mark.parametrize("wrapper", ["{}", '<a href="/detail">{}</a>'])
def test_partition_html_a_figure_in_a_list_leaves_the_other_parents_unchanged(
    wrapper: str, list_html: str, figure_parent: str
):
    figure = wrapper.format(
        '<figure><img src="/d.png" alt="Diagram"><figcaption>Caption.</figcaption></figure>'
    )
    html_text = "<html><body><h1>Guide</h1>{}<p>Text after the list.</p></body></html>"

    with_figure, without_figure = (
        _parent_texts(partition_html(text=html_text.format(list_html.format(figure=f))))
        for f in (figure, "")
    )

    assert with_figure.pop("Diagram") == figure_parent
    assert with_figure.pop("Caption.") == figure_parent
    assert with_figure == without_figure


@pytest.mark.parametrize("unique_element_ids", [True, False])
@pytest.mark.parametrize("list_html", ["<ul><li>{}</li></ul>", "<dl><dd>{}</dd></dl>"])
@pytest.mark.parametrize(
    ("main_html", "figure_parent"),
    [
        ("<main>{}</main>", None),
        ("<main><ul><li>Inner step{}</li></ul></main>", "Inner step"),
        ('<main><ul><li><a href="/x">{}</a>Inner step</li></ul></main>', "Inner step"),
    ],
)
def test_partition_html_accepts_a_figure_in_a_main_inside_a_list_item(
    main_html: str, figure_parent: str | None, list_html: str, unique_element_ids: bool
):
    """Traversal starts at `<main>`, so the list item around it never takes part."""
    figure = '<figure><img src="/d.png" alt="Diagram"><figcaption>Caption.</figcaption></figure>'
    list_html = list_html.format(main_html.format(figure))

    elements = partition_html(
        text=f'<html><body><div data-page-number="3">{list_html}</div></body></html>',
        unique_element_ids=unique_element_ids,
    )

    parent_texts = _parent_texts(elements)
    assert parent_texts["Diagram"] == figure_parent
    assert parent_texts["Caption."] == figure_parent
    assert {e.metadata.page_number for e in elements} == {3}


@pytest.mark.parametrize("unique_element_ids", [True, False])
@pytest.mark.parametrize("heading", ["", "<h1>Guide</h1>"])
@pytest.mark.parametrize(
    "item_html",
    [
        '<a href="/detail">{}Outer step</a>',
        '<a href="/detail">{}</a>Outer step',
        "{}Outer step",
        "{}<p>Outer step</p>",
        '{}<a href="/detail">Outer step</a>',
        "<div>{}</div>Outer step",
        "<div>{}Outer step</div>",
    ],
)
def test_partition_html_parents_a_figure_to_a_list_item_label_that_follows_it(
    item_html: str, heading: str, unique_element_ids: bool
):
    figure = '<figure><img src="/d.png" alt="Diagram"><figcaption>Caption.</figcaption></figure>'
    item_html = item_html.format(figure)

    elements = partition_html(
        text=(
            f'<html><body><div data-page-number="1">{heading}<ul>'
            f"<li>{item_html}<ul><li>Inner step</li></ul></li><li>Next step</li>"
            "</ul></div></body></html>"
        ),
        unique_element_ids=unique_element_ids,
    )

    section = "Guide" if heading else None
    # -- document order is unchanged --
    assert [e.text for e in elements if e.text != "Guide"] == [
        "Diagram",
        "Caption.",
        "Outer step",
        "Inner step",
        "Next step",
    ]
    parent_texts = _parent_texts(elements)
    parent_texts.pop("Guide", None)
    assert parent_texts == {
        "Diagram": "Outer step",
        "Caption.": "Outer step",
        "Outer step": section,
        "Inner step": "Outer step",
        "Next step": section,
    }
    exported = elements_to_html(elements)
    assert [exported.count(f'id="{e.id}"') for e in elements] == [1] * len(elements)


def test_partition_html_makes_a_list_item_of_a_definition_that_starts_with_a_figure():
    elements = partition_html(
        text=(
            '<dl><dt>Term</dt><dd><figure><img src="/d.png" alt="Diagram"></figure>Outer step'
            "<ul><li>Inner step</li></ul></dd></dl>"
        )
    )

    assert next(e for e in elements if e.text == "Outer step").category == "ListItem"
    parent_texts = _parent_texts(elements)
    assert parent_texts["Diagram"] == "Outer step"
    assert parent_texts["Inner step"] == "Outer step"


def test_partition_html_keeps_a_nested_figure_with_its_own_list_item():
    """The outer item's `ListItem` comes last here, and doesn't claim the inner item's figure."""
    elements = partition_html(
        text=(
            '<ul><li><img src="/i.png" alt="Icon"><ul><li>Inner'
            '<figure><img src="/f.png" alt="Diagram"></figure></li></ul><p>• Outer</p></li></ul>'
        )
    )

    assert _parent_texts(elements)["Diagram"] == "Inner"


@pytest.mark.parametrize("alt", ["", "Diagram"])
@pytest.mark.parametrize(
    ("html_text", "linked_text"),
    [
        ('<a href="/post">{}<h3>Post title</h3></a>', "Post title"),
        ('<a href="/post">{}Post title</a>', "Post title"),
        ('<a href="/post"><div>{}</div><p>Post title</p></a>', "Post title"),
        ('<ul><li><a href="/post">{}Outer step</a></li></ul>', "Outer step"),
    ],
)
def test_partition_html_links_the_text_of_a_link_that_starts_with_a_figure(
    html_text: str, linked_text: str, alt: str
):
    figure = f'<figure><img src="/t.png" alt="{alt}"></figure>'

    image, text = partition_html(text=html_text.format(figure))

    assert isinstance(image, Image)
    assert image.metadata.link_urls is None
    assert text.text == linked_text
    assert text.metadata.link_texts == [linked_text]
    assert text.metadata.link_urls == ["/post"]


@pytest.mark.parametrize(("alt", "linked_text"), [("Diagram", "Diagram"), ("", "Caption.")])
def test_partition_html_links_the_figure_when_a_link_holds_nothing_else(alt: str, linked_text: str):
    elements = partition_html(
        text=(
            f'<a href="/post"><figure><img src="/t.png" alt="{alt}">'
            "<figcaption>Caption.</figcaption></figure></a>"
        )
    )

    linked = [e for e in elements if e.metadata.link_urls]
    assert [e.text for e in linked] == [linked_text]
    assert linked[0].metadata.link_urls == ["/post"]


def test_partition_html_leaves_a_figure_in_an_item_without_text_under_the_heading():
    elements = partition_html(
        text=(
            "<html><body><h1>Guide</h1><ul><li>First step</li>"
            '<li><a href="/x"><figure><img src="/d.png" alt="Diagram"></figure></a></li>'
            "<li>Last step</li></ul></body></html>"
        )
    )

    assert _parent_texts(elements) == {
        "Guide": None,
        "First step": "Guide",
        "Diagram": "Guide",
        "Last step": "Guide",
    }


@pytest.mark.parametrize(
    ("caption", "expected"),
    [
        # -- text after a leading icon --
        (
            '<img src="/icon.png" alt="Icon">Diagram legend',
            [("Image", "Icon", 2), ("FigureCaption", "Diagram legend", 2)],
        ),
        # -- several paragraphs, one with its own page number --
        (
            '<p>First paragraph.</p><p data-page-number="3">Second paragraph.</p>',
            [("FigureCaption", "First paragraph.", 2), ("FigureCaption", "Second paragraph.", 3)],
        ),
        # -- nested wrappers --
        (
            "<div><div><p>Nested caption.</p></div></div>",
            [("FigureCaption", "Nested caption.", 2)],
        ),
        # -- code and tables keep their own types, a heading is caption text --
        (
            "<h2>Caption heading</h2><pre>x = 2</pre>"
            "<table><tr><td>Value</td><td>20</td></tr></table><p>Caption end.</p>",
            [
                ("FigureCaption", "Caption heading", 2),
                ("CodeSnippet", "x = 2", 2),
                ("Table", "Value 20", 2),
                ("FigureCaption", "Caption end.", 2),
            ],
        ),
    ],
)
def test_partition_html_keeps_all_figcaption_text_a_figure_caption(
    caption: str, expected: list[tuple[str, str, int]]
):
    html_text = (
        '<html><body><div data-page-number="1"><figure><img src="/d.png" alt="Diagram">'
        f'<figcaption data-page-number="2">{caption}</figcaption>Text after the caption.'
        "</figure><p>Text after the figure.</p></div></body></html>"
    )

    elements = partition_html(text=html_text)

    assert [(e.category, e.text, e.metadata.page_number) for e in elements] == [
        ("Image", "Diagram", 1),
        *expected,
        ("UncategorizedText", "Text after the caption.", 1),
        ("UncategorizedText", "Text after the figure.", 1),
    ]
    assert all(e.metadata.parent_id is None for e in elements)


def test_partition_html_keeps_link_and_emphasis_metadata_on_a_wrapped_caption():
    html_text = (
        '<html><body><figure><img src="/d.png" alt="Diagram"><figcaption><div><p>The '
        '<a href="/guide">guide</a> has <b>bold</b> text.</p></div></figcaption></figure>'
        "</body></html>"
    )

    _, caption = partition_html(text=html_text)

    assert isinstance(caption, FigureCaption)
    assert caption.text == "The guide has bold text."
    assert caption.metadata.link_texts == ["guide"]
    assert caption.metadata.link_urls == ["/guide"]
    assert caption.metadata.emphasized_text_contents == ["bold"]
    assert caption.metadata.emphasized_text_tags == ["b"]


@pytest.mark.parametrize(
    "figure_content",
    [
        '<h2>Diagram details</h2><img src="/d.png" alt="Diagram">',
        '<div><h2>Diagram details</h2></div><img src="/d.png" alt="Diagram">',
        '<figcaption><h2>Diagram details</h2></figcaption><img src="/d.png" alt="Diagram">',
        '<details><summary>Diagram details</summary><img src="/d.png" alt="Diagram"></details>',
    ],
)
def test_partition_html_a_heading_in_a_figure_does_not_take_over_the_text_after_it(
    figure_content: str,
):
    """As a `Title` it became the parent of the paragraph, and `chunk_by_title` grouped them."""
    elements = partition_html(
        text=(
            f"<h1>Section</h1><figure>{figure_content}</figure>"
            "<p>Paragraph after the figure is here.</p>"
            "<h2>Subsection</h2><p>Paragraph in the subsection is here.</p>"
        )
    )

    assert _parent_texts(elements) == {
        "Section": None,
        "Diagram details": "Section",
        "Diagram": "Section",
        "Paragraph after the figure is here.": "Section",
        "Subsection": "Section",
        "Paragraph in the subsection is here.": "Subsection",
    }
    assert next(e for e in elements if e.text == "Diagram details").category == "FigureCaption"
    assert [c.text for c in chunk_by_title(elements, combine_text_under_n_chars=0)] == [
        "Section\n\nDiagram details\n\nDiagram\n\nParagraph after the figure is here.",
        "Subsection\n\nParagraph in the subsection is here.",
    ]


@pytest.mark.parametrize(
    "item_html",
    [
        "Step<figure>{img}<figcaption><h4>Fig</h4></figcaption></figure>",
        "Step<figure><h4>Fig</h4>{img}</figure>",
        'Step<a href="/detail"><figure>{img}<figcaption><h4>Fig</h4></figcaption></figure></a>',
        "<figure>{img}<figcaption><h4>Fig</h4></figcaption></figure>Step",
    ],
)
def test_partition_html_a_heading_in_a_figure_does_not_end_the_list_item(item_html: str):
    """As a `Title` it became the parent of the item's later blocks, including its nested list."""
    item_html = item_html.format(img='<img src="/d.png" alt="Diagram">')

    elements = partition_html(
        text=(
            f"<h1>Guide</h1><ul><li>{item_html}<p>More about the step</p>"
            "<ul><li>Inner</li></ul></li><li>Next step</li></ul>"
        )
    )

    assert _parent_texts(elements) == {
        "Guide": None,
        "Step": "Guide",
        "Diagram": "Step",
        "Fig": "Step",
        "More about the step": "Step",
        "Inner": "Step",
        "Next step": "Guide",
    }
    assert next(e for e in elements if e.text == "Fig").category == "FigureCaption"


def test_partition_html_keeps_the_headings_of_a_main_inside_an_unclosed_figure():
    """Traversal starts at `<main>`, so its headings aren't the figure's."""
    title, paragraph = partition_html(
        text=(
            '<body><figure><img src="/d.png" alt="Diagram">'
            "<main><h1>Page title</h1><p>The first paragraph is here.</p></main></body>"
        )
    )

    assert title.category == "Title"
    assert paragraph.metadata.parent_id == title.id


@pytest.mark.parametrize(
    "figure_content",
    [
        "<main><h2>Fig</h2><figcaption>X</figcaption></main>",
        "<main><h2>Fig</h2></main><figcaption>X</figcaption>",
        "<h2>Fig</h2><figcaption><main>X</main></figcaption>",
    ],
)
def test_partition_html_handles_a_nested_main_in_a_figure_like_the_rest_of_the_figure(
    figure_content: str,
):
    """Traversal starts at the outer `<main>`, so the figure is traversed with all it contains."""
    elements = partition_html(
        text=(
            f"<main><h1>Section</h1><figure>{figure_content}</figure>"
            "<p>Paragraph after the figure is here.</p></main>"
        )
    )

    assert _parent_texts(elements) == {
        "Section": None,
        "Fig": "Section",
        "X": "Section",
        "Paragraph after the figure is here.": "Section",
    }
    assert [e.category for e in elements[1:3]] == ["FigureCaption", "FigureCaption"]


def test_partition_html_treats_a_figcaption_outside_a_figure_as_ordinary_inline_text():
    """It has no figure to caption, so it can label a list item or be part of a paragraph."""
    elements = partition_html(
        text=(
            "<ul><li><figcaption>Label</figcaption><ul><li>Inner</li></ul></li></ul>"
            "<div>Before <figcaption>label</figcaption> after</div>"
        )
    )

    assert [(e.category, e.text) for e in elements] == [
        ("ListItem", "Label"),
        ("ListItem", "Inner"),
        ("UncategorizedText", "Before label after"),
    ]
    assert _parent_texts(elements)["Inner"] == "Label"


def test_partition_html_keeps_a_caption_after_an_unclosed_ruby_reading():
    """A caption in a figure ends the reading as other blocks do, so it isn't removed with it."""
    elements = partition_html(
        text="<figure><ruby>\u6f22<rt>kan<figcaption>Caption.</figcaption></figure>"
    )

    assert [(e.category, e.text) for e in elements] == [
        ("UncategorizedText", "\u6f22"),
        ("FigureCaption", "Caption."),
    ]


def test_partition_html_removes_display_math_with_the_ruby_reading_it_is_in():
    """Unlike a caption, display math doesn't end the reading, so the base text isn't split."""
    elements = partition_html(
        text='<ruby>\u6f22<rt><math display="block" alttext="kan"></math></rt></ruby>\u5b57'
    )

    assert [e.text for e in elements] == ["\u6f22\u5b57"]
