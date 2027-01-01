from __future__ import annotations

import codecs
import io
import re
from typing import IO, Any, Optional

from unstructured.documents.elements import Element
from unstructured.file_utils.file_conversion import convert_file_to_html_text_using_pandoc
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.partition.html import partition_html
from unstructured.telemetry import partition_runtime_telemetry

DETECTION_ORIGIN: str = "rtf"

# -- the code page of each `\fcharsetN`. None is for a charset that pandoc reads right: that of
# -- Western European fonts and that of symbol fonts. A font with any other uses the document's.
_CODE_PAGE_BY_CHARSET = {
    0: None,
    2: None,
    128: 932,
    129: 949,
    130: 1361,
    134: 936,
    136: 950,
    161: 1253,
    162: 1254,
    163: 1258,
    177: 1255,
    178: 1256,
    186: 1257,
    204: 1251,
    222: 874,
    238: 1250,
    254: 437,
    255: 850,
}

_RTF_TOKEN_RE = re.compile(
    rb"(?P<hex>\\'[0-9a-fA-F]{2}(?:[\r\n]*\\'[0-9a-fA-F]{2})*)"
    rb"|\\(?P<word>[a-zA-Z]+)(?P<number>-?\d{1,10})?(?P<space> )?"
    rb"|\\[^a-zA-Z]|[{}]",
    re.DOTALL,
)
_RTF_ESCAPE_RE = re.compile(rb"\\(?:'|u-?\d)")
_RTF_UNICODE_RE = re.compile(rb"[\r\n]*\\u(-?\d{1,10}) ?")
# -- one character of the text that follows `\uN`, for readers that don't know that control word. A
# -- character that isn't ASCII takes several bytes in a file that pandoc reads as UTF-8.
_RTF_FALLBACK_RE = re.compile(rb"[\r\n]*(?:\\'[0-9a-fA-F]{2}|[^\\{}\r\n])")
_RTF_UTF8_FALLBACK_RE = re.compile(rb"[\r\n]*(?:\\'[0-9a-fA-F]{2}|[^\\{}\r\n][\x80-\xbf]*)")
# -- one byte of text, which in UTF-8 is a character of its own only if it is ASCII --
_RTF_PLAIN_BYTE_RE = re.compile(rb"[\r\n]*([^\\{}\r\n])")
_RTF_UTF8_PLAIN_BYTE_RE = re.compile(rb"[\r\n]*([^\\{}\r\n\x80-\xff])")
_RTF_APOSTROPHE_RE = re.compile(rb"\r*'")


@partition_runtime_telemetry("rtf")
def partition_rtf(
    filename: Optional[str] = None,
    *,
    file: Optional[IO[bytes]] = None,
    metadata_filename: Optional[str] = None,
    metadata_last_modified: Optional[str] = None,
    **kwargs: Any,
) -> list[Element]:
    """Partitions an RTF document. The document is first converted to HTML and then
    partitioned using partition_html.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    metadata_last_modified
        The last modified date for the document.
    """
    exactly_one(filename=filename, file=file)

    last_modified = get_last_modified_date(filename) if filename else None

    if file is not None:
        rtf = file.read()
    else:
        assert filename is not None
        with open(filename, "rb") as f:
            rtf = f.read()

    html_text = convert_file_to_html_text_using_pandoc(
        source_format="rtf", file=io.BytesIO(_decode_rtf_text(rtf))
    )

    return partition_html(
        text=html_text,
        metadata_filename=metadata_filename or filename,
        metadata_file_type=FileType.RTF,
        metadata_last_modified=metadata_last_modified or last_modified,
        detection_origin=DETECTION_ORIGIN,
        **kwargs,
    )


def _decode_rtf_text(rtf: bytes) -> bytes:
    r"""`rtf` with the characters it escapes as `\'hh` and `\uN` in a form that pandoc reads right.

    `\'hh` is a byte in the code page of the current font, or else of the document. Pandoc reads it
    as Windows-1252 whatever the code page is, so text in Russian or Polish comes out garbled. It
    also drops the letter after `\uN?` (before version 3.13) and reads an emoji, which takes two
    `\uN`, as two unknown characters (before 3.12.1).
    """
    if not _RTF_ESCAPE_RE.search(rtf):
        return rtf

    out: list[bytes] = []
    code_page_by_font: dict[int, int | None] = {}
    document_code_page: int | None = None
    default_font = 0
    # -- the font and the number of characters to skip after `\uN`, which end with their group --
    font: int | None = None
    skip = 1
    groups: list[tuple[int | None, int]] = []
    copied = pos = 0
    word_end = -1  # -- where the last control word ends, when no space ends it --
    # -- UTF-8 is the better form: an escape in the name of a style gets into the text --
    is_utf8 = _is_utf8(rtf)
    escape = _escape_as_utf8 if is_utf8 else _escape_as_ascii

    while token := _RTF_TOKEN_RE.search(rtf, pos):
        start, pos = token.span()
        word, number = token["word"], int(token["number"] or 0)
        current_font = default_font if font is None else font
        text = None

        if token["hex"]:
            code_page = code_page_by_font.get(current_font, document_code_page)
            if encoding := _encoding_of(code_page):
                text, pos = _read_hex_text(rtf, token, encoding, is_utf8)
        elif word == b"u" and token["number"]:
            text, pos = _read_unicode_text(rtf, start, skip, is_utf8)
        elif word == b"uc" and token["number"]:
            skip = number
            # -- `_escape_as_ascii()` writes one character after each `\uN` --
            out += [rtf[copied:start], b"\\uc1"]
            copied = token.end("number")
        elif word == b"ansicpg":
            document_code_page = number
            if _encoding_of(number):
                # -- pandoc warns that the text is garbled in any other code page --
                out += [rtf[copied:start], b"\\ansicpg1252"]
                copied = token.end("number")
        elif word == b"f":
            font = number
        elif word == b"plain":
            font = None
        elif word == b"deff":
            default_font = number
        elif word == b"fcharset" and number in _CODE_PAGE_BY_CHARSET:
            code_page_by_font[current_font] = _CODE_PAGE_BY_CHARSET[number]
        elif word == b"cpg":
            code_page_by_font[current_font] = number
        elif word == b"bin":
            pos += max(number, 0)  # -- raw bytes, such as those of a picture --
        elif token[0] == b"{":
            groups.append((font, skip))
        elif token[0] == b"}" and groups:
            font, skip = groups.pop()

        if text is not None:
            # -- without the space, a letter would be read as part of the control word --
            out += [rtf[copied:start], b" " if start == word_end else b"", escape(text)]
            copied = pos
        elif word and not token["space"]:
            word_end = pos

        if (text is not None or token["hex"]) and _RTF_APOSTROPHE_RE.match(rtf, pos):
            # -- pandoc rejects a document with an apostrophe right after a `\'hh` --
            out += [rtf[copied:pos], b"{}"]
            copied = pos

    return b"".join([*out, rtf[copied:]])


def _is_utf8(rtf: bytes) -> bool:
    """Whether pandoc reads `rtf` as UTF-8.

    It reads the whole file as Latin-1 when any byte of it isn't UTF-8, like those of a picture.
    """
    try:
        rtf.decode()
    except UnicodeDecodeError:
        return False
    return True


def _escape_as_utf8(text: str) -> bytes:
    return b"".join(b"\\'%02x" % ord(c) if c.isascii() else c.encode() for c in text)


def _escape_as_ascii(text: str) -> bytes:
    utf_16 = text.encode("utf-16-le")
    code_units = [low | high << 8 for low, high in zip(utf_16[::2], utf_16[1::2])]
    return b"".join(b"\\'%02x" % n if n < 0x80 else b"\\u%d\\'3f" % n for n in code_units)


def _encoding_of(code_page: int | None) -> str | None:
    """The name of the Python codec for a Windows `code_page`, None when there is no such codec."""
    try:
        return codecs.lookup(f"cp{code_page}").name
    except LookupError:
        return None


def _read_as_windows_1252(error: UnicodeError) -> tuple[str, int]:
    """Error handler that reads a byte with no meaning in its code page the way pandoc does."""
    assert isinstance(error, UnicodeDecodeError)
    return error.object[error.start : error.end].decode("cp1252", "replace"), error.end


codecs.register_error("unstructured_rtf", _read_as_windows_1252)


def _read_hex_text(
    rtf: bytes, token: re.Match[bytes], encoding: str, is_utf8: bool
) -> tuple[str, int]:
    r"""The text of a run of `\'hh` and the position where it ends."""
    decoder = codecs.getincrementaldecoder(encoding)("unstructured_rtf")
    text = decoder.decode(bytes.fromhex(re.sub(rb"[\\'\r\n]", b"", token["hex"]).decode()))
    end = token.end()
    # -- the second byte of a Chinese, Japanese or Korean character can be written as a letter --
    plain_byte_re = _RTF_UTF8_PLAIN_BYTE_RE if is_utf8 else _RTF_PLAIN_BYTE_RE
    if decoder.getstate()[0] and (second := plain_byte_re.match(rtf, end)):
        text += decoder.decode(second[1])
        end = second.end()
    return text + decoder.decode(b"", final=True), end


def _read_unicode_text(rtf: bytes, start: int, skip: int, is_utf8: bool) -> tuple[str, int]:
    r"""The text of a run of `\uN` and the position where it ends.

    `skip` is the number of characters after each `\uN` that stand in for it. A character above
    U+FFFF takes two `\uN`, one for each UTF-16 code unit.
    """
    fallback_re = _RTF_UTF8_FALLBACK_RE if is_utf8 else _RTF_FALLBACK_RE
    code_units = bytearray()
    end = start
    while unicode := _RTF_UNICODE_RE.match(rtf, end):
        code_units += (int(unicode[1]) & 0xFFFF).to_bytes(2, "little")
        end = unicode.end()
        for _ in range(skip):
            if not (fallback := fallback_re.match(rtf, end)):
                break
            end = fallback.end()
    return code_units.decode("utf-16-le", "replace"), end
