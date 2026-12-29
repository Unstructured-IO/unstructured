"""Test encoding detection error handling (PR #4071)."""

from __future__ import annotations

import codecs
import io
import os
import pickle
import sys
import tempfile
from unittest.mock import patch

import pytest

from test_unstructured.unit_utils import http_response
from unstructured.errors import UnprocessableEntityError
from unstructured.file_utils.encoding import (
    detect_file_encoding,
    find_declared_encoding,
    read_response_text,
    read_txt_file,
)


def test_charset_detection_failure():
    """Test encoding detection failure with memory safety checks."""
    large_data = bytes(range(256)) * 4096  # 1MiB of deterministic binary data

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(large_data)
        temp_file_path = f.name

    try:
        detect_result = {"encoding": None, "confidence": None}
        with patch("unstructured.file_utils.encoding.detect", return_value=detect_result):
            with pytest.raises(UnprocessableEntityError) as exc_info:
                detect_file_encoding(filename=temp_file_path)

            exception = exc_info.value

            assert "Unable to determine file encoding" in str(exception)

            # Ensure no .object attribute that would store file content (prevents memory bloat)
            # See: https://docs.python.org/3/library/exceptions.html#UnicodeError.object
            assert not hasattr(exception, "object")

            # Exception should be lightweight regardless of file size
            exception_memory = sys.getsizeof(exception)
            serialized_size = len(pickle.dumps(exception))

            assert exception_memory < 10_000  # Small in-memory footprint
            assert serialized_size < 10_000  # Small serialization footprint
    finally:
        os.unlink(temp_file_path)


def test_decode_failure():
    """Test decode failure with memory safety checks."""
    # Invalid UTF-16: BOM followed by odd number of bytes
    invalid_utf16 = b"\xff\xfe" + b"A\x00B\x00" + b"\x00"

    detect_result = {"encoding": "utf-16", "confidence": 0.95}
    with patch("unstructured.file_utils.encoding.detect", return_value=detect_result):
        with pytest.raises(UnprocessableEntityError) as exc_info:
            detect_file_encoding(file=invalid_utf16)

        exception = exc_info.value

        assert "detected 'utf-16' but decode failed" in str(exception)

        # Ensure no .object attribute that would store file content (prevents memory bloat)
        # See: https://docs.python.org/3/library/exceptions.html#UnicodeError.object
        assert not hasattr(exception, "object")

        # Exception should be lightweight
        exception_memory = sys.getsizeof(exception)
        serialized_size = len(pickle.dumps(exception))

        assert exception_memory < 10_000  # Small in-memory footprint
        assert serialized_size < 10_000  # Small serialization footprint


@pytest.mark.parametrize("encoding", ["utf-8", "UTF_8", "utf8"])
@pytest.mark.parametrize("from_file", [False, True])
def test_read_txt_file_drops_a_utf8_bom_when_utf8_is_given_explicitly(
    tmp_path, encoding: str, from_file: bool
):
    data = b"\xef\xbb\xbfFirst line\nSecond line\n"
    path = tmp_path / "bom.txt"
    path.write_bytes(data)

    if from_file:
        _, text = read_txt_file(file=data, encoding=encoding)
    else:
        _, text = read_txt_file(filename=str(path), encoding=encoding)

    assert text == "First line\nSecond line\n"


@pytest.mark.parametrize("encoding", ["utf-8", "unknown-codec"])
def test_read_txt_file_leaves_already_decoded_text_alone(encoding: str):
    stream = io.StringIO("first\ufeffsecond")
    stream.read(5)

    assert read_txt_file(file=stream, encoding=encoding) == (encoding, "\ufeffsecond")


def test_read_txt_file_accepts_the_locale_encoding_for_a_file_with_a_bom(tmp_path):
    path = tmp_path / "bom.txt"
    path.write_bytes(b"\xef\xbb\xbfFirst line\n")

    encoding, text = read_txt_file(filename=str(path), encoding="locale")

    assert encoding == "locale"
    assert text.endswith("First line\n")


@pytest.mark.parametrize("file", [b"", io.BytesIO(b"")])
def test_read_txt_file_does_not_look_up_the_codec_of_empty_content(file):
    assert read_txt_file(file=file, encoding="unknown-codec") == ("unknown-codec", "")


# -- read_response_text() ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "body", "text"),
    [
        # -- no charset: `requests` assumes ISO-8859-1, but a valid UTF-8 body is read as UTF-8 --
        ("text/html", "Café — 中文 “quote”".encode("utf-8"), "Café — 中文 “quote”"),
        # -- a UTF-8 BOM is dropped, as it is for a file --
        ("text/html", codecs.BOM_UTF8 + "Café".encode("utf-8"), "Café"),
        # -- a body that is not valid UTF-8 keeps the ISO-8859-1 reading --
        ("text/html", "Le café est fermé.".encode("latin-1"), "Le café est fermé."),
        # -- a declared charset is used as before, even when the body is also valid UTF-8 --
        ("text/html; charset=windows-1252", "It’s “cp1252”".encode("cp1252"), "It’s “cp1252”"),
        (
            "text/html; charset=iso-8859-1",
            "Café".encode("utf-8"),
            "Café".encode("utf-8").decode("latin-1"),
        ),
    ],
)
def test_read_response_text_without_an_explicit_encoding(content_type: str, body: bytes, text: str):
    assert read_response_text(http_response(body, content_type)) == text


@pytest.mark.parametrize(
    "content_type",
    [
        # -- `Message.get_content_charset()` raises `TypeError` on Python 3.11 and 3.12 --
        "text/html; charset*=x; charset*0=y",
        # -- and `ValueError` for an index with more digits than `int()` converts --
        f"text/html; charset*{'1' * 4301}=x",
    ],
    ids=["mixed-charset-parameters", "huge-continuation-index"],
)
def test_read_response_text_ignores_a_malformed_charset_parameter(content_type: str):
    response = http_response("Le café est fermé.".encode("latin-1"), content_type)

    assert read_response_text(response) == "Le café est fermé."


def test_read_response_text_prefers_an_explicit_encoding_to_the_declared_charset():
    body = "Türkçe bir cümle: şu güzel çiçekler.".encode("cp1254")

    text = read_response_text(http_response(body, "text/html; charset=utf-8"), encoding="cp1254")

    assert text == "Türkçe bir cümle: şu güzel çiçekler."


def test_read_response_text_decodes_an_explicit_encoding_strictly():
    with pytest.raises(UnicodeDecodeError):
        read_response_text(http_response(b"caf\xe9", "text/html"), encoding="utf-8")


# -- find_declared_encoding() --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "body", "expected_value"),
    [
        ("text/html; charset=windows-1251", "Привет, мир".encode("cp1251"), "cp1251"),
        ('text/html;Charset="koi8-r"', "Привет, мир".encode("koi8-r"), "koi8-r"),
        # -- the larger codec is used when the body is valid in it, as in a browser --
        ("text/html; charset=shift_jis", "髙﨑様".encode("cp932"), "cp932"),
        ("text/html; charset=iso-8859-2", "Příliš žluťoučký".encode("iso8859-2"), "iso8859-2"),
        # -- browsers use the Windows codecs for Turkish and Thai punctuation --
        ("text/html; charset=iso-8859-9", "“Işık”".encode("cp1254"), "cp1254"),
        ("text/html; charset=iso-8859-11", "“สวัสดี”".encode("cp874"), "cp874"),
        ("text/html; charset=tis-620", "“สวัสดี”".encode("cp874"), "cp874"),
        ("text/html; charset=windows-874", "“สวัสดี”".encode("cp874"), "cp874"),
        # -- text of a Windows code page has C1 controls when it is read as ISO-8859 --
        ("text/plain; charset=iso-8859-2", "gęślą jaźń".encode("cp1250"), None),
        ("text/plain; charset=iso-8859-2", "Příliš žluťoučký".encode("cp1250"), None),
        ("text/plain; charset=iso-8859-15", "It’s 5 €".encode("cp1252"), None),
        # -- almost any text is valid in these, so a wrong header can't be told from a right one --
        ("text/plain; charset=iso-8859-1", "It’s 5 €".encode("cp1252"), None),
        ("text/plain; charset=iso-8859-1", b"caf\xe9 \x81", None),
        ("text/plain; charset=windows-1252", "Привет, мир".encode("cp1251"), None),
        ("text/plain; charset=utf-16", "Привет, мир!".encode("cp1251"), None),
        ("text/plain; charset=unicode_escape", "Привет, мир".encode("cp1251"), None),
        # -- no charset declared, `requests` assumes ISO-8859-1 --
        ("text/html", "Привет, мир".encode("cp1251"), None),
        # -- valid UTF-8 and a BOM tell more than the header, and need no encoding to be read --
        ("text/html; charset=iso-8859-1", "Café".encode("utf-8"), None),
        ("text/html; charset=windows-1251", "Привет, мир".encode("utf-16"), None),
        ("text/html; charset=windows-1251", codecs.BOM_UTF8 + b"Caf\xe9", None),
        # -- not valid in the declared charset, or no such text encoding --
        ("text/html; charset=utf-8", "Café fermé".encode("latin-1"), None),
        ("text/html; charset=windows-1251", b"\x98 " + "Привет, мир".encode("cp1251"), None),
        ("text/html; charset=windows-874", b"\x81 " + "สวัสดี".encode("cp874"), None),
        ("text/html; charset=x-unknown", "Café fermé".encode("latin-1"), None),
        ("text/html; charset=hex", "Café fermé".encode("latin-1"), None),
    ],
)
def test_find_declared_encoding(content_type: str, body: bytes, expected_value: str | None):
    assert find_declared_encoding(http_response(body, content_type)) == expected_value
