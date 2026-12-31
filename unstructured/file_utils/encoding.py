import codecs
import contextlib
import re
import warnings
from email.message import Message
from html.parser import HTMLParser
from typing import IO, TYPE_CHECKING, List, Optional, Tuple, Union

import regex
from charset_normalizer import detect, from_bytes

from unstructured.errors import UnprocessableEntityError
from unstructured.partition.common.common import convert_to_bytes

if TYPE_CHECKING:
    import requests

ENCODE_REC_THRESHOLD = 0.8


class EncodingDetectionWarning(UserWarning):
    """A legacy or BOM-less UTF-16/32 encoding was inferred rather than specified.

    Automatic detection is heuristic, even at high confidence. Callers that prefer
    an exception to potentially incorrect text can promote this warning to an error
    using Python's warnings filters. Pass the source encoding explicitly to avoid
    statistical detection. UTF-8/ASCII and Unicode BOMs do not produce this warning.
    """


# popular encodings from https://en.wikipedia.org/wiki/Popularity_of_text_encodings
# This list is not an exhaustive list of valid encodings or a detection allowlist.
COMMON_ENCODINGS = [
    "utf_8",
    "iso_8859_1",
    "iso_8859_6",
    "iso_8859_8",
    "ascii",
    "big5",
    "utf_16",
    "utf_16_be",
    "utf_16_le",
    "utf_32",
    "utf_32_be",
    "utf_32_le",
    "euc_jis_2004",
    "euc_jisx0213",
    "euc_jp",
    "euc_kr",
    "gb18030",
    "shift_jis",
    "shift_jis_2004",
    "shift_jisx0213",
]

# The encodings an HTML page can declare for itself, by the name of the Python codec. The list is
# fixed because Python reads almost any bytes as UTF-16 without an error, and because it has text
# codecs that no page is written in, such as "raw_unicode_escape".
HTML_DECLARED_CODECS = {
    *(f"cp{n}" for n in range(1250, 1259)),
    *(f"iso8859-{n}" for n in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16)),
    *("koi8-r", "koi8-u", "cp866", "mac-roman"),
    *("shift_jis", "cp932", "euc_jp", "euc_kr", "cp949"),
    *("gb2312", "gbk", "gb18030", "big5", "big5hkscs"),
}

# The larger codec that browsers use for these names. It is tried first, because the two read some
# of the same bytes differently. The declared one is the fallback, for a page that the larger one
# can't read: "big5hkscs" lacks six characters that "big5" has, and "cp1254" and "cp874" leave some
# bytes undefined. Those two have curly quotes, "€" and "…" where ISO-8859 has control characters.
HTML_CODEC_SUPERSETS = {
    "shift_jis": "cp932",
    "euc_kr": "cp949",
    "gb2312": "gbk",
    "big5": "big5hkscs",
    "iso8859-9": "cp1254",
    "iso8859-11": "cp874",
}


# -- "µ" belongs to no alphabet in Unicode, so it is not counted --
_NON_LATIN_LETTER_RE = regex.compile(r"[^\P{L}\p{Latin}\p{Common}]")

# -- the letters outside ASCII of languages that Windows-1252 cannot write in full --
_NON_WESTERN_ALPHABETS = (
    "ąćęłńóśźż",  # -- Polish --
    "áäčďéěíĺľňóôŕřšťúůýž",  # -- Czech and Slovak --
    "áéíóöőúüű",  # -- Hungarian --
    "âăîșşțţ",  # -- Romanian --
    "ćčđšž",  # -- Croatian, Bosnian, Serbian and Slovenian --
    "çë",  # -- Albanian --
    "âçəğıîöşûü",  # -- Turkish and Azerbaijani --
    "ąčęėįšųūž",  # -- Lithuanian --
    "āčēģīķļņōŗšūž",  # -- Latvian --
    "ċġħż",  # -- Maltese --
)
# -- and of those it can --
_WESTERN_ALPHABETS = (
    "àáâãçéêíóôõúü",  # -- Portuguese --
    "áéíñóúü",  # -- Spanish and Irish --
    "àâæçèéêëîïôœùûüÿ",  # -- French --
    "àèéìíîòóùú",  # -- Italian --
    "àçèéíïòóúü",  # -- Catalan --
    "äöüß",  # -- German --
    "äåæèéóôöøü",  # -- Danish, Norwegian, Swedish and Finnish --
    "áæéíðóöúýþ",  # -- Icelandic --
    "àáèéêëíïóöúü",  # -- Dutch --
    "äõöšüž",  # -- Estonian --
)
# -- a symbol where a word has a letter, as in "za¿ó³æ" for the Polish "zażółć" --
_SYMBOL_IN_A_WORD_RE = re.compile(r"[¹²³¼½¾£¥ªº¿¡]\w|\w[¿¡£¥¼¾]")
_C1_CONTROL_RE = re.compile(r"[\x80-\x9f]")


def format_encoding_str(encoding: str) -> str:
    """Format input encoding string (e.g., `utf-8`, `iso-8859-1`, etc).
    Parameters
    ----------
    encoding
        The encoding string to be formatted (e.g., `UTF-8`, `utf_8`, `ISO-8859-1`, `iso_8859_1`,
        etc).
    """
    formatted_encoding = encoding.lower().replace("_", "-")

    # Special case for Arabic and Hebrew charsets with directional annotations
    annotated_encodings = ["iso-8859-6-i", "iso-8859-6-e", "iso-8859-8-i", "iso-8859-8-e"]
    if formatted_encoding in annotated_encodings:
        formatted_encoding = formatted_encoding[:-2]  # remove the annotation

    return formatted_encoding


def validate_encoding(encoding: str) -> bool:
    """Checks if an encoding string is valid. Helps to avoid errors in cases where
    invalid encodings are extracted from malformed documents."""
    for common_encoding in COMMON_ENCODINGS:
        if format_encoding_str(common_encoding) == format_encoding_str(encoding):
            return True
    return False


def _decode(byte_data: bytes, encoding: str, final: bool) -> str:
    """Decode strictly. With `final=False`, an incomplete trailing sequence is not an error."""
    if final:
        return byte_data.decode(encoding)
    return codecs.getincrementaldecoder(encoding)().decode(byte_data, final=False)


def detect_file_encoding(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    *,
    final: bool = True,
) -> Tuple[str, str]:
    """Decode bytes using a Unicode BOM, strict UTF-8, or best-effort character-set detection.

    A successful decode is not evidence that a guessed encoding is correct.
    Emit EncodingDetectionWarning for statistical legacy/BOM-less UTF-16/32
    detection, so applications can either retain best-effort behavior or reject it.
    UTF-8/ASCII is the default text convention, not a proof of the source encoding.

    Pass `final=False` when the bytes are only a prefix of a longer document. A multi-byte
    sequence cut off at the end of the prefix is then left out instead of failing the decode.
    Every other undecodable byte still fails.
    """
    if filename:
        with open(filename, "rb") as f:
            byte_data = f.read()
    elif file is not None:
        byte_data = convert_to_bytes(file)
    else:
        raise FileNotFoundError("No filename nor file were specified")

    # UTF-32 must precede UTF-16: their little-endian BOMs share a prefix.
    bom_encoding = next(
        (
            encoding
            for bom, encoding in (
                (codecs.BOM_UTF32_LE, "utf-32"),
                (codecs.BOM_UTF32_BE, "utf-32"),
                (codecs.BOM_UTF8, "utf-8-sig"),
                (codecs.BOM_UTF16_LE, "utf-16"),
                (codecs.BOM_UTF16_BE, "utf-16"),
            )
            if byte_data.startswith(bom)
        ),
        None,
    )
    encoding = bom_encoding
    # -- Pure ASCII keeps its detected `ascii` label. NUL is excluded because BOM-less UTF-16/32
    # -- pads ASCII characters with NUL bytes, which UTF-8 also accepts.
    if encoding is None and not byte_data.isascii() and b"\x00" not in byte_data:
        # Valid UTF-8 is structurally unlikely by accident, while permissive single-byte
        # codecs accept anything. Detectors can still prefer one at full confidence when
        # the only non-ASCII bytes are a single character such as U+200B or U+00AD.
        try:
            _decode(byte_data, "utf-8", final)
            encoding = "utf-8"
        except UnicodeDecodeError:
            pass
    if encoding is None:
        result = detect(byte_data)
        encoding = result["encoding"]
        confidence = result["confidence"]

        if encoding is None or confidence is None or confidence < ENCODE_REC_THRESHOLD:
            # Latin-1 decodes every byte, so first-success decoding masks errors and
            # makes later codecs unreachable. Rank real candidates without excluding
            # valid encodings such as cp932/cp1254 just because they are uncommon.
            # Disable unconditional fallback matches for likely binary/non-text input.
            best = from_bytes(byte_data, enable_fallback=False).best()
            if best is None:
                raise UnprocessableEntityError(
                    "Unable to determine file encoding. Specify the source encoding with "
                    "encoding=, or check whether the file is a supported text document."
                ) from None
            encoding = best.encoding

    # Do not expose a UnicodeError's input payload in the public exception.
    try:
        file_text = _decode(byte_data, encoding, final)
        canonical_encoding = codecs.lookup(encoding).name
    except (UnicodeError, LookupError):
        raise UnprocessableEntityError(
            f"File encoding detection failed: detected '{encoding}' but decode failed. "
            "Specify the source encoding with encoding=, or check the file contents."
        ) from None

    if bom_encoding is None and canonical_encoding not in {"ascii", "utf-8", "utf-8-sig"}:
        warnings.warn(
            f"The file encoding was inferred as '{encoding}'. Automatic detection may be "
            "ambiguous and can produce incorrect text. Pass encoding= to specify the "
            "source encoding.",
            EncodingDetectionWarning,
            stacklevel=2,
        )

    formatted_encoding = format_encoding_str(encoding)

    return formatted_encoding, file_text


def read_txt_file(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    encoding: Optional[str] = None,
) -> Tuple[str, str]:
    """Extracts document metadata from a plain text document."""
    if filename:
        if encoding:
            formatted_encoding = format_encoding_str(encoding)
            with open(filename, encoding=formatted_encoding) as f:
                try:
                    file_text = f.read()
                except (UnicodeDecodeError, UnicodeError) as error:
                    raise error
        else:
            formatted_encoding, file_text = detect_file_encoding(filename)
    elif file is not None:
        if encoding:
            formatted_encoding = format_encoding_str(encoding)
            try:
                file_content = file if isinstance(file, bytes) else file.read()
                if isinstance(file_content, bytes):
                    file_text = file_content.decode(formatted_encoding)
                else:
                    # The caller already decoded this stream. Preserve its text as read.
                    return formatted_encoding, file_content
            except (UnicodeDecodeError, UnicodeError) as error:
                raise error
        else:
            formatted_encoding, file_text = detect_file_encoding(file=file)
    else:
        raise FileNotFoundError("No filename was specified")

    # Match the automatic UTF-8 BOM handling when decoding with an explicit UTF-8 alias.
    # "locale" is valid for `open()` but is not a registered codec, so it cannot be looked up.
    if (
        encoding
        and formatted_encoding != "locale"
        and file_text.startswith("\ufeff")
        and codecs.lookup(formatted_encoding).name == "utf-8"
    ):
        file_text = file_text[1:]

    return formatted_encoding, file_text


class _MetaEncodingParser(HTMLParser):
    """Finds the encoding named by the first `<meta>` tag that declares one.

    Only a `charset` attribute counts, or the charset in `content` when `http-equiv` is
    "content-type". Anywhere else, such as in a description or a script, "charset=" is just text.
    """

    # -- older Python releases look for tags inside a title --
    CDATA_CONTENT_ELEMENTS = ("script", "style", "title")

    declared_encoding: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag != "meta" or self.declared_encoding:
            return
        # -- reversed, because the first of two attributes with the same name counts --
        attributes = {name: value or "" for name, value in reversed(attrs)}
        if attributes.get("charset"):
            self.declared_encoding = attributes["charset"]
        elif attributes.get("http-equiv", "").lower() == "content-type":
            content = attributes.get("content", "")
            if match := re.search(r"charset\s*=\s*[\"']?([^\s\"';]+)", content, re.IGNORECASE):
                self.declared_encoding = match[1]


def find_html_declared_encoding(content: bytes) -> Optional[str]:
    """The encoding an HTML page names in a `<meta>` tag, or else in its XML declaration.

    The `<meta>` tag must end within the first 2048 bytes. Comments don't count towards those, but
    nothing after the first 4096 bytes is looked at. The XML declaration must be the very first
    thing in the page and end within 1024 bytes. The limits also bound the time this can take.
    """
    # -- As in a browser, "<!-->" is a whole comment, and one that is never closed hides the rest.
    # -- Not every Python release of `HTMLParser` reads "<!-->" that way, so do it here --
    head = re.sub(rb"<!(?=--).*?(?:-->|\Z)", b"", content[:4096], flags=re.DOTALL)[:2048]
    parser = _MetaEncodingParser()
    # -- older Python releases raise `AssertionError` for broken markup such as "<![x[" --
    with contextlib.suppress(AssertionError):
        parser.feed(head.decode("iso-8859-1"))
    return parser.declared_encoding or find_xml_declared_encoding(content)


def find_xml_declared_encoding(content: bytes) -> Optional[str]:
    """The encoding named in an XML declaration in the first 1024 bytes, if any."""
    xml_declaration = re.match(
        rb"<\?xml[^>]*?encoding\s*=\s*[\"']([^\"'>\s]+)[\"'][^>]*>", content[:1024]
    )
    return xml_declaration[1].decode("iso-8859-1") if xml_declaration else None


def _decode_as_html_declares(content: bytes) -> Optional[str]:
    """Decode an HTML page with the encoding it declares for itself.

    None when there is no declaration, when it names an encoding that is neither ISO-8859-1 nor in
    `HTML_DECLARED_CODECS`, or when `content` is not valid in that encoding or its superset.
    """
    declared_encoding = find_html_declared_encoding(content)
    if not declared_encoding:
        return None
    try:
        codec = codecs.lookup(format_encoding_str(declared_encoding)).name
    except (LookupError, ValueError):  # -- ValueError is for a name with a NUL character --
        return None
    if codec not in HTML_DECLARED_CODECS and codec != "iso8859-1":
        return None

    # -- browsers read ISO-8859-1 as Windows-1252, which has curly quotes where it has controls --
    supersets = {**HTML_CODEC_SUPERSETS, "iso8859-1": "cp1252"}
    for candidate in (supersets.get(codec), codec):
        if candidate:
            try:
                return content.decode(candidate)
            except UnicodeDecodeError:
                pass
    return None


def read_html_file(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    encoding: Optional[str] = None,
) -> str:
    """Return the text of an HTML page in a file.

    Like `read_txt_file()`, except for a page that declares ISO-8859-1. Browsers read that as
    Windows-1252, but statistical detection can mistake a short page for Windows-1250 or code page
    852. But the label can be wrong too, as in a Polish or Cyrillic page made with an editor's
    default template. So what was detected is kept, unless it cannot be right and Windows-1252 can.
    """
    if encoding:
        return read_txt_file(filename=filename, file=file, encoding=encoding)[1]

    if filename:
        with open(filename, "rb") as f:
            content = f.read()
    elif file is not None:
        content = convert_to_bytes(file)
    else:
        raise FileNotFoundError("No filename was specified")

    detected_encoding, text = read_txt_file(file=content)
    if (
        detected_encoding.startswith("utf")
        or not _declares_latin_1(content)
        or _NON_LATIN_LETTER_RE.search(text)
    ):
        return text
    declared_text = _decode_as_html_declares(content)
    if declared_text and _is_misread_western_text(text, declared_text):
        return declared_text
    return text


def _is_misread_western_text(detected_text: str, western_text: str) -> bool:
    """True when `detected_text` cannot be right, and `western_text`, of the same page, can.

    Text with C1 controls is Windows-1252 read as ISO-8859-1. Otherwise the letters decide: those of
    "Licitaçăo nş" are in no one alphabet, while those of "Licitação nº" are all Portuguese.
    """
    if _C1_CONTROL_RE.search(detected_text):
        return True
    return (
        not _has_letters_of_one_alphabet(detected_text, _NON_WESTERN_ALPHABETS)
        and _has_letters_of_one_alphabet(western_text, _WESTERN_ALPHABETS)
        and not _SYMBOL_IN_A_WORD_RE.search(western_text)
    )


def _has_letters_of_one_alphabet(text: str, alphabets: Tuple[str, ...]) -> bool:
    """True when one of `alphabets` has all the letters of `text` that are not in ASCII."""
    letters = {c for c in text.lower() if c.isalpha() and not c.isascii() and c not in "ªºµ"}
    return any(letters.issubset(alphabet) for alphabet in alphabets)


def _declares_latin_1(content: bytes) -> bool:
    """True when an HTML page declares ISO-8859-1, by any of its names."""
    try:
        return codecs.lookup(find_html_declared_encoding(content) or "").name == "iso8859-1"
    except (LookupError, ValueError):  # -- ValueError is for a name with a NUL character --
        return False


def read_response_text(
    response: "requests.Response", encoding: Optional[str] = None, *, is_html: bool = False
) -> str:
    """Return the body of an HTTP `response` as text.

    An explicit `encoding` is decoded strictly, as `read_txt_file()` does. Otherwise the charset
    declared in the Content-Type header is used, the same as `response.text`.

    When the header declares no charset, `requests` reads any `text/*` type as ISO-8859-1 (the
    RFC 2616 default), which turns UTF-8 into mojibake. A body that is valid UTF-8 is read as
    UTF-8 instead, the same as a file. With `is_html=True`, a body that is not valid UTF-8 is read
    in the encoding the page itself declares, if it is valid in that encoding. Any other body is
    still read by `response.text`. Statistical detection is not used here: without a declared
    charset it can misread Latin-1 text that ISO-8859-1 gets right.
    """
    if encoding:
        return read_txt_file(file=response.content, encoding=encoding)[1]

    # NOTE(tanishqbaweja): `response.encoding` is ISO-8859-1 both when the header declares that
    # charset and when it declares none, so read the charset from the header itself.
    header = Message()
    header["Content-Type"] = response.headers.get("Content-Type", "")
    try:
        declared_charset = header.get_content_charset()
    except (TypeError, ValueError):  # -- malformed charset parameter, which `requests` ignores --
        return response.text

    if not declared_charset:
        try:
            return response.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
        if is_html and (text := _decode_as_html_declares(response.content)) is not None:
            return text

    return response.text


def find_declared_encoding(response: "requests.Response") -> Optional[str]:
    """The encoding to read the body of `response` in, by the charset its Content-Type declares.

    None when the body is best read like a file: the header declares no charset, the body starts
    with a Unicode BOM or is valid UTF-8, or it is not valid in the declared charset. So this only
    replaces a statistical guess.

    None also for a charset that is not in `HTML_DECLARED_CODECS`, such as UTF-16 or ISO-8859-1, and
    for Windows-1252. Almost any bytes are valid in those, and servers send the last two for text in
    any encoding, so the header tells less than the text does.

    None also when the text would contain C1 control characters. Real text has none, but the curly
    quotes and some letters of a Windows code page become those when a server labels it ISO-8859.

    The larger codec that browsers use for a name is preferred, such as cp932 for Shift_JIS.
    """
    content = response.content
    content_type = response.headers.get("Content-Type", "")
    # -- `response.encoding` is ISO-8859-1 for a `text/*` type that declares no charset --
    if not response.encoding or not re.search(r";\s*charset\s*=", content_type, re.IGNORECASE):
        return None
    if content.startswith(
        (codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_BE)
    ):
        return None
    try:
        content.decode("utf-8")
        return None
    except UnicodeDecodeError:
        pass

    try:
        codec = codecs.lookup(format_encoding_str(response.encoding)).name
    except (LookupError, ValueError):  # -- ValueError is for a name with a NUL character --
        return None
    if codec not in HTML_DECLARED_CODECS or codec == "cp1252":
        return None

    # -- browsers read ISO-8859-9 as Windows-1254, which has curly quotes where it has controls --
    supersets = {**HTML_CODEC_SUPERSETS, "iso8859-9": "cp1254"}
    for candidate in (supersets.get(codec), codec):
        if candidate:
            with contextlib.suppress(UnicodeDecodeError):
                if not re.search(r"[\x80-\x9f]", content.decode(candidate)):
                    return candidate
    return None
