from __future__ import annotations

import io

import pytest
from pytest_mock import MockFixture

from test_unstructured.unit_utils import assert_round_trips_through_JSON, example_doc_path
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Table, Title
from unstructured.partition.rtf import _decode_rtf_text, partition_rtf


def test_partition_rtf_from_filename():
    elements = partition_rtf(example_doc_path("fake-doc.rtf"))

    assert len(elements) > 0
    assert elements[0] == Title("My First Heading")
    assert elements[-1] == Table(
        text="Column 1 Column 2 Row 1, Cell 1 Row 1, Cell 2 Row 2, Cell 1 Row 2, Cell 2"
    )


def test_partition_rtf_from_file():
    with open(example_doc_path("fake-doc.rtf"), "rb") as f:
        elements = partition_rtf(file=f)

    assert len(elements) > 0
    assert elements[0] == Title("My First Heading")


# -- character encoding --------------------------------------------------------------------------


def _partition_rtf_body(body: bytes, code_page: int, charset: int) -> str:
    """The text of an RTF document with `body`. Font 1 has `charset`, font 2 is Western."""
    rtf = (
        rb"{\rtf1\ansi\ansicpg%d\deff0{\fonttbl{\f0 Arial;}{\f1\fcharset%d Arial;}"
        rb"{\f2\fcharset0 Arial;}}%b\par}"
    ) % (code_page, charset, body)
    return "\n".join(e.text for e in partition_rtf(file=io.BytesIO(rtf)))


@pytest.mark.parametrize(
    ("text", "code_page", "charset"),
    [
        ("Привет, мир", 1251, 204),
        ("Zażółć gęślą jaźń", 1250, 238),
        ("Καλημέρα κόσμε", 1253, 161),
        ("İyi günler, ağaç", 1254, 162),
        ("שלום עולם", 1255, 177),
        ("你好世界", 936, 134),
        ("こんにちは", 932, 128),
        ("안녕하세요", 949, 129),
    ],
)
def test_partition_rtf_reads_text_in_the_code_page_of_the_font_or_document(
    text: str, code_page: int, charset: int
):
    escaped = b"".join(b"\\'%02x" % byte for byte in text.encode(f"cp{code_page}"))

    assert _partition_rtf_body(rb"\f1 " + escaped, 1252, charset) == text
    assert _partition_rtf_body(rb"\f0 " + escaped, code_page, 0) == text


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        # -- the font ends with its group, and `\plain` goes back to the default font --
        (rb"caf\'e9 {\f1 \'ec\'e8\'f0} caf\'e9", "café мир café"),
        (rb"\f1 \'ec\'e8\'f0\plain  caf\'e9", "мир café"),
        # -- a letter right after a control word or a line break in the source --
        (b"\\f1\\b\\'ec\\'e8\r\n\\'f0", "мир"),
        # -- pandoc fails on an apostrophe right after a `\'hh` --
        (rb"\f1 \'ef'\'ff\'f2\'fc", "п'ять"),
        # -- picture data is not text --
        (rb"\f1 {\pict\bin7 }{\'ec\}\'ec\'e8\'f0", "мир"),
    ],
)
def test_partition_rtf_follows_the_current_font(body: bytes, expected_text: str):
    assert _partition_rtf_body(body, code_page=1252, charset=204) == expected_text


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        # -- a picture --
        (rb"caf\'e9 na\'efve{\pict\jpegblip\bin4 " + b"\xff\xd8\xff\xe0}", "café naïve\nimage"),
        (rb"\f1 \'ec\'e8\'f0{\pict\jpegblip\bin4 " + b"\xff\xd8\xff\xe0}", "мир\nimage"),
        # -- a letter that is not escaped --
        (rb"\uc0 It\u8217 s a " + b"caf\xe9", "It’s a café"),
        (rb"\f1 \'ec\'e8\'f0 " + b"caf\xe9", "мир café"),
    ],
)
def test_partition_rtf_reads_a_document_with_bytes_that_are_not_utf_8(
    body: bytes, expected_text: str
):
    assert _partition_rtf_body(body, code_page=1252, charset=204) == expected_text


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        (rb"a\u39?' b", "a'' b"),
        (rb"caf\u233?' b", "café' b"),
        # -- in a Western font, which is left to pandoc --
        (rb"\f2 'caf\'e9'", "'café'"),
        # -- the same in a document that is not UTF-8 --
        (b"\xe9 " + rb"a\u39?' b", "é a'' b"),
        (b"\xe9 " + rb"caf\u233?' b", "é café' b"),
        (b"\xe9 caf\\u233?\r' b", "é café' b"),
        (b"\xe9 " + rb"\f1 \'ef'\'ff\'f2\'fc", "é п'ять"),
    ],
)
def test_partition_rtf_reads_an_apostrophe_right_after_an_escaped_character(
    body: bytes, expected_text: str
):
    # -- pandoc fails on an apostrophe right after a `\'hh` --
    assert _partition_rtf_body(body, code_page=1252, charset=204) == expected_text


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        # -- the character that stands in for `\uN` takes one, two, three or four bytes --
        (r"caf\u233é and \u8217?s — Zoë", "café and ’s — Zoë"),
        (r"\u8217’s — Zoë", "’s — Zoë"),
        (r"\u-10179😀\u-8704😀! — Zoë", "😀! — Zoë"),
        (r"\uc2 \u20320éé\u22909é? — Zoë", "你好 — Zoë"),
        # -- the first byte of a two-byte character, without the second --
        (r"\f1 \'83é — Zoë", "ƒé — Zoë"),
    ],
)
def test_partition_rtf_keeps_utf_8_characters_that_are_not_escaped(body: str, expected_text: str):
    assert _partition_rtf_body(body.encode(), code_page=1252, charset=128) == expected_text


def test_decode_rtf_text_keeps_a_utf_8_document_valid():
    rtf = r"{\rtf1\ansi\ansicpg932 \u233é\u8217’ \'83é\'83😀 \'83\u233é Zoë\par}".encode()
    assert _decode_rtf_text(rtf).decode() == (r"{\rtf1\ansi\ansicpg1252 é’ ƒéƒ😀 ƒé Zoë\par}")


def test_decode_rtf_text_returns_a_document_without_escapes_as_it_is():
    rtf = rb"{\rtf1\ansi\ansicpg1251\uc1 {\ul Plain} text\par}"
    assert _decode_rtf_text(rtf) is rtf


def test_partition_rtf_does_not_add_the_name_of_a_style_to_the_text():
    # -- "Nagłówek" --
    rtf = rb"{\rtf1\ansi\ansicpg1250{\stylesheet{\s1 Nag\'b3\'f3wek;}}\pard\s1 Tekst\par}"
    assert [e.text for e in partition_rtf(file=io.BytesIO(rtf))] == ["Tekst"]


def test_partition_rtf_reads_a_western_font_in_a_document_with_another_code_page():
    text = _partition_rtf_body(rb"\f2 caf\'e9 \f0 \'ec\'e8\'f0", code_page=1251, charset=204)
    assert text == "café мир"


def test_partition_rtf_reads_a_byte_that_is_not_in_the_code_page_as_western():
    # -- Windows has "€" at this place in its Chinese code page, but Python's codec does not --
    assert _partition_rtf_body(rb"\f1 100\'80", code_page=1252, charset=134) == "100€"


def test_partition_rtf_reads_a_two_byte_character_that_ends_with_a_plain_letter():
    # -- the second byte of these is "\\", "X" and "@" --
    text = _partition_rtf_body(rb"\f1 \'83\'5c\'83X\'83@", code_page=1252, charset=128)
    assert text == "ソスァ"


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        (rb"It\u8217?s fine", "It’s fine"),
        (rb"It\u8217\'92s fine", "It’s fine"),
        (rb"\uc0 It\u8217 s fine", "It’s fine"),
        (rb"\uc2 \u20320\'c4\'e3\u22909\'ba\'c3 {\uc1 \u20320?}\u22909??", "你好 你好"),
        (rb"Well done \u-10179?\u-8704?!", "Well done 😀!"),
        (b"Well done \\u-10179?\r\n\\u-8704?!", "Well done 😀!"),
        (rb"a\u92?b \u123?c\u125?", r"a\b {c}"),
    ],
)
def test_partition_rtf_reads_unicode_characters(body: bytes, expected_text: str):
    assert _partition_rtf_body(body, code_page=1252, charset=0) == expected_text


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_rtf_from_filename_gets_filename_from_filename_arg():
    elements = partition_rtf(example_doc_path("fake-doc.rtf"))

    assert len(elements) > 0
    assert all(e.metadata.filename == "fake-doc.rtf" for e in elements)


def test_partition_rtf_from_file_gets_filename_None():
    with open(example_doc_path("fake-doc.rtf"), "rb") as f:
        elements = partition_rtf(file=f)

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


def test_partition_rtf_from_filename_prefers_metadata_filename():
    elements = partition_rtf(example_doc_path("fake-doc.rtf"), metadata_filename="orig-name.rtf")

    assert len(elements) > 0
    assert all(element.metadata.filename == "orig-name.rtf" for element in elements)


def test_partition_rtf_from_file_prefers_metadata_filename():
    with open(example_doc_path("fake-doc.rtf"), "rb") as f:
        elements = partition_rtf(file=f, metadata_filename="orig-name.rtf")

    assert all(e.metadata.filename == "orig-name.rtf" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_rtf_gets_the_RTF_MIME_type_in_metadata_filetype():
    RTF_MIME_TYPE = "text/rtf"
    elements = partition_rtf(example_doc_path("fake-doc.rtf"))
    assert all(e.metadata.filetype == RTF_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{RTF_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_rtf_pulls_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2024-06-14T16:01:29"
    mocker.patch(
        "unstructured.partition.rtf.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_rtf("example-docs/fake-doc.rtf")

    assert elements[0].metadata.last_modified == filesystem_last_modified


def test_partition_rtf_prefers_metadata_last_modified(mocker: MockFixture):
    metadata_last_modified = "2024-06-14T16:01:29"
    mocker.patch(
        "unstructured.partition.rtf.get_last_modified_date", return_value="2029-07-05T09:24:28"
    )

    elements = partition_rtf(
        "example-docs/fake-doc.rtf", metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# -- other ---------------------------------------------------------------------------------------


def test_partition_rtf_with_json():
    elements = partition_rtf(filename=example_doc_path("fake-doc.rtf"))
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_on_partition_rtf():
    file_path = example_doc_path("fake-doc.rtf")
    elements = partition_rtf(filename=file_path)

    chunk_elements = partition_rtf(file_path, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_rtf_element_metadata_has_languages():
    filename = "example-docs/fake-doc.rtf"
    elements = partition_rtf(filename=filename)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_rtf_respects_detect_language_per_element():
    filename = "example-docs/language-docs/eng_spa_mult.rtf"
    elements = partition_rtf(filename=filename, detect_language_per_element=True)
    langs = [element.metadata.languages for element in elements]
    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]
