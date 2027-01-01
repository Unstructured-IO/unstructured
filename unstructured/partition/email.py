"""Provides `partition_email()` function.

Suitable for use with `.eml` files, which can be exported from many email clients.
"""

from __future__ import annotations

import base64
import codecs
import copy
import datetime as dt
import email
import email.encoders
import email.errors
import email.header
import email.policy
import email.utils
import errno
import io
import os
import re
from email.headerregistry import BaseHeader, HeaderRegistry
from email.message import EmailMessage, Message, MIMEPart
from functools import cached_property
from typing import IO, Any, Final, Iterator, cast

from dateutil import parser

from unstructured.documents.elements import Element, ElementMetadata
from unstructured.file_utils.encoding import (
    HTML_CODEC_SUPERSETS,
    HTML_DECLARED_CODECS,
    detect_file_encoding,
    find_html_declared_encoding,
    find_xml_declared_encoding,
)
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common import EXPECTED_ATTACHMENT_ERRORS
from unstructured.partition.common.metadata import (
    get_last_modified_date,
    is_attachment_element,
    mark_as_attachment_element,
    new_attachment_id,
)
from unstructured.partition.html import partition_html
from unstructured.partition.text import partition_text
from unstructured.telemetry import partition_runtime_telemetry

VALID_CONTENT_SOURCES: Final[tuple[str, ...]] = ("text/html", "text/plain")

# -- the characters for which `email.utils.formataddr()` quotes a display name, and those it then
# -- escapes with a backslash --
_SPECIALS_RE: Final[re.Pattern[str]] = re.compile(r'[][\\()<>@,:;".]')
_ESCAPES_RE: Final[re.Pattern[str]] = re.compile(r'[\\"]')

# -- an RFC 2047 encoded-word such as "=?euc-kr?B?s9fAzw==?=": its charset, and all that follows --
_ENCODED_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"=\?([\w.:-]+)((?:\*[\w-]*)?\?[bq]\?[ ->@-~]+\?=)", re.ASCII | re.IGNORECASE
)
# -- encoded-words with only white space between them, which Python joins, and the bytes next to
# -- them that are neither encoded nor ASCII. The email parser reads each as one of these surrogates
_ENCODED_WORDS_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![\udc80-\udcff])[\udc80-\udcff]*{_ENCODED_WORD_RE.pattern}"
    rf"(?:\s*{_ENCODED_WORD_RE.pattern}|[\udc80-\udcff])*",
    re.ASCII | re.IGNORECASE,
)
# -- what Python reads in an encoded-word that is not in the charset of its label: a C1 control, or
# -- this character for a byte that it cannot read
_MISREAD_RE: Final[re.Pattern[str]] = re.compile(r"[\x80-\x9f\ufffd]")
# -- With a GB 2312 label, also a letter of a script such as Armenian, Hebrew or Arabic. That is
# -- almost always a character that GBK adds, such as "請", whose bytes are this letter in UTF-8
_MISREAD_GBK_RE: Final[re.Pattern[str]] = re.compile(r"[\x80-\x9f\u0480-\u07ff\ufffd]")

# -- how many different non-ASCII bytes a text attachment needs before its encoding is guessed. With
# -- fewer, a Windows-1252 "°" or "’" is often detected as a multi-byte encoding such as Big5, which
# -- reads the symbol and the ASCII letter after it as one character. Different bytes are counted
# -- because repeating a symbol adds no evidence: "21°C" on each of 40 lines is still misread. --
_MIN_DISTINCT_NON_ASCII_BYTES: Final[int] = 8
_BOMS: Final[tuple[bytes, ...]] = (
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
)
# -- Bytes that show that a text is UTF-8 and not Windows-1252: a BOM at the start, a curly quote,
# -- dash, ellipsis, "€" or "™", which are mojibake such as "â€™" in Windows-1252, or a byte that
# -- Windows-1252 does not define, as in "Á" or "č".
_UTF_8_SIGN_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"\A\xef\xbb\xbf|\xe2[\x80\x82\x84][\x80-\xbf]|[\x81\x8d\x8f\x90\x9d]"
)

# -- "surrogateescape" decodes the bytes that Windows-1252 does not define as these surrogates. They
# -- become the control characters with the same number, as in ISO-8859-1 and in web browsers.
_UNDEFINED_IN_WINDOWS_1252: Final[dict[int, int]] = {
    0xDC00 + byte: byte for byte in b"\x81\x8d\x8f\x90\x9d"
}


def _windows_superset(charset: str) -> str | None:
    """The Windows code page that text labelled `charset` can really be written in, if any."""
    try:
        return {"euc_kr": "cp949", "gb2312": "gbk", "iso8859-1": "cp1252"}.get(
            codecs.lookup(charset).name
        )
    except LookupError:
        return None


def _relabel_encoded_word(word: re.Match[str]) -> str:
    """The RFC 2047 encoded-word `word`, labelled with the charset it is really written in.

    Mail programs label a header like a text part, so `_part_content()` tells which charsets these
    are and when each is used. UTF-8 is tried for Korean labels too, because Python already reads
    "É" in UTF-8 correctly in such a word, also next to Korean text in EUC-KR. A word keeps its
    label when Python reads all of it, and when the other charsets cannot read all of it either.

    A UTF-8 BOM at the start shows that a word is UTF-8, whatever its label. The BOM is left out.
    """
    charset, encoded_text = word.groups()
    try:
        payload = email.header.decode_header(word[0])[0][0]
    except email.errors.HeaderParseError:  # -- not valid Base64 --
        return word[0]

    # -- Python cannot read some addresses that have an empty word, so a BOM alone is kept --
    without_bom = payload.removeprefix(codecs.BOM_UTF8)
    if without_bom != payload and without_bom.strip():
        try:
            without_bom.decode("utf-8")
            return f"=?utf-8?B?{base64.b64encode(without_bom).decode()}?="
        except UnicodeDecodeError:
            pass

    superset = _windows_superset(charset)
    if superset is None:
        return word[0]
    # -- Python reads as UTF-8 the bytes that are not valid in the charset of the label --
    text = payload.decode(charset, "surrogateescape")
    text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    if not (_MISREAD_GBK_RE if superset == "gbk" else _MISREAD_RE).search(text):
        return word[0]

    can_be_utf_8 = superset != "cp1252" or _UTF_8_SIGN_RE.search(payload)
    for candidate in ("utf-8", superset) if can_be_utf_8 else (superset,):
        try:
            payload.decode(candidate)
            return f"=?{candidate}{encoded_text}"
        except UnicodeDecodeError:
            pass
    return word[0]


def _has_split_character(words: str, not_decoded: set[str]) -> bool:
    """Whether Python reads a character that is split between two of the encoded-words `words`.

    Python joins adjacent words, and then reads as UTF-8 the bytes that are not valid in the charset
    of their word. So it reads "É" when one word ends with its first byte and the next word starts
    with its second byte. Another label for only one of these words would lose the character.

    Python leaves the words in `not_decoded` as they are, so they are not decoded here either.
    """
    parts: list[bytes] = []
    end = 0
    for word in _ENCODED_WORD_RE.finditer(words):
        parts.append(words[end : word.start()].strip().encode("ascii", "surrogateescape"))
        end = word.end()
        if word[0] in not_decoded:
            parts.append(word[0].encode("ascii"))
            continue
        try:
            payload = email.header.decode_header(word[0])[0][0]
        except email.errors.HeaderParseError:  # -- not valid Base64 --
            continue
        try:
            text = payload.decode(word[1], "surrogateescape")
        except (LookupError, UnicodeError):
            text = payload.decode("ascii", "surrogateescape")
        try:
            parts.append(text.encode("utf-8", "surrogateescape"))
        except UnicodeEncodeError:  # -- half of a surrogate pair, so the words are kept as well --
            return True
    parts.append(words[end:].encode("ascii", "surrogateescape"))

    read_apart = "".join(part.decode("utf-8", "ignore") for part in parts)
    return b"".join(parts).decode("utf-8", "ignore") != read_apart


def _without_line_breaks(word: re.Match[str]) -> str:
    """The RFC 2047 encoded-word `word`, with a space for each CR and LF in its text."""
    try:
        payload, charset = email.header.decode_header(word[0])[0]
    except email.errors.HeaderParseError:  # -- not valid Base64 --
        return word[0]
    text = base64.b64encode(payload.translate(bytes.maketrans(b"\r\n", b"  "))).decode()
    return f"=?{charset}?B?{text}?="


class _HeaderRegistry(HeaderRegistry):
    """Parses a header as `email.policy.default` does, after correcting its encoded-words.

    Text that only looks like an encoded-word, such as part of a Message-ID or of a multipart
    boundary, is not changed. Python does not decode it, so it is still in the parsed header.
    """

    def __call__(self, name: str, value: str) -> BaseHeader:
        """The parsed header `name`, whose unparsed text is `value`."""
        try:
            header = super().__call__(name, value)
        except ValueError:  # -- Python rejects an address with an encoded line break in its name --
            value = _ENCODED_WORD_RE.sub(_without_line_breaks, value)
            header = super().__call__(name, value)

        # -- Content-Type and Content-Disposition have parameters, and as text they are unparsed --
        params = getattr(header, "params", None)
        parsed_text = str(header) if params is None else " ".join(params.values())
        not_decoded = {word[0] for word in _ENCODED_WORD_RE.finditer(parsed_text)}

        def relabel(words: re.Match[str]) -> str:
            if _has_split_character(words[0], not_decoded):
                return words[0]
            return _ENCODED_WORD_RE.sub(
                lambda word: word[0] if word[0] in not_decoded else _relabel_encoded_word(word),
                words[0],
            )

        corrected_value = _ENCODED_WORDS_RE.sub(relabel, value)
        if corrected_value == value:
            return header
        try:
            return super().__call__(name, corrected_value)
        except ValueError:  # -- a corrected label can uncover an encoded line break --
            corrected_value = _ENCODED_WORD_RE.sub(_without_line_breaks, corrected_value)
            return super().__call__(name, corrected_value)


class _EmailPolicy(email.policy.EmailPolicy):
    """`email.policy.default`, but serializing a message writes each header as it was received.

    Python folds a long header again, and one that is not ASCII whatever `refold_source` says. That
    raises when the header has a character that no charset can read, and an attached email that
    cannot be serialized stops the email it is attached to from being partitioned.
    """

    def fold_binary(self, name: str, value: str) -> bytes:
        """The header `name` as bytes, where `value` is its unparsed text."""
        return f"{name}: {value}{self.linesep}".encode("ascii", "surrogateescape")


# -- The parser gives this policy to each part of the email too. --
_EMAIL_POLICY: Final = _EmailPolicy(header_factory=_HeaderRegistry())


def _is_ascii(charset: str) -> bool:
    """Whether Python reads the charset label `charset` as US-ASCII."""
    try:
        return codecs.lookup(charset).name == "ascii"
    except LookupError:
        return False


def _declared_encoding(document: bytes, subtype: str) -> str | None:
    """The encoding to read an HTML or XML attachment in, if it declares one that can decode it.

    As in browsers, an HTML document is read in the larger Windows encoding when it declares one
    that has such a superset, e.g. "’" in a document that declares ISO-8859-1. The declared encoding
    is the fallback, because Windows-1252 leaves five bytes undefined.
    """
    supersets: dict[str, str] = {}
    if subtype == "html":
        encoding = find_html_declared_encoding(document)
        supersets = {**HTML_CODEC_SUPERSETS, "iso8859-1": "cp1252"}
    elif subtype == "xml":
        encoding = find_xml_declared_encoding(document)
    else:
        return None
    if not encoding:
        return None
    try:
        # -- An ASCII declaration cannot be UTF-16 or UTF-32, even if decoding succeeds.
        # -- Include Latin-1 explicitly since attachments lack the HTTP Latin-1 default. --
        codec = codecs.lookup(encoding).name
    except (LookupError, ValueError):
        return None
    if codec not in HTML_DECLARED_CODECS and codec != "iso8859-1":
        return None

    for candidate in (supersets.get(codec), codec):
        if candidate:
            try:
                document.decode(candidate)
                return candidate
            except UnicodeDecodeError:
                pass
    return None


def _part_content(part: MIMEPart) -> str | bytes | Message:
    """Read MIME content, detecting text encoding if its charset name is unknown.

    Korean mail clients label text written in code page 949 as `ks_c_5601-1987` or `euc-kr`.
    Python reads those labels as strict EUC-KR (KS X 1001), which lacks most Hangul syllables
    (8,822 of 11,172, such as "똠" or "뷁"), so each of them became U+FFFD. Such text is decoded
    as EUC-KR when it is valid EUC-KR, as before, and otherwise as cp949, its superset, the way
    browsers read these labels.

    Chinese text labelled `gb2312` is decoded as GB 2312 when it is valid GB 2312, as before. If
    not, it is decoded as UTF-8 when it is valid UTF-8, because UTF-8 text can carry this label
    too, and GBK would read the end of a UTF-8 character and an ASCII letter after it as one
    character. Otherwise it is decoded as GBK (code page 936), which has characters that GB 2312
    lacks, such as "镕". The last step is not GB 18030, which can read a damaged character and the
    digits after it as one character.

    Text labelled `iso-8859-1` is decoded as Windows-1252, as web browsers do. They differ only in
    the bytes 0x80-0x9F, which are control characters in ISO-8859-1 and characters such as "€" in
    Windows-1252. The five bytes that Windows-1252 does not define stay control characters. It is
    decoded as UTF-8 when it is valid UTF-8 and has a BOM, punctuation such as "’" or "€", or one of
    those five bytes, as in "MÁLAGA".

    Known limit: UTF-8 text with none of these, such as "ESPAÑA", is decoded as Windows-1252. Being
    valid UTF-8 is not enough, because Windows-1252 text such as "JOSÉ’S" can be valid UTF-8 by
    chance.

    A text part that declares no charset is US-ASCII (RFC 2045), so Python replaces each other byte
    in it with U+FFFD. Mail programs do leave out the charset of UTF-8 text, of a CSV attachment in
    particular, so such text is read as UTF-8, of which US-ASCII is a subset, when it is valid
    UTF-8. Other encodings cannot be told apart reliably, so their bytes are still replaced.
    """
    charset = part.get_content_charset()
    is_text = part.get_content_maintype() == "text"
    superset = _windows_superset(charset) if is_text and charset else None
    if charset and superset:
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            if superset == "cp1252":
                if _UTF_8_SIGN_RE.search(payload):
                    try:
                        return payload.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        pass
                text = payload.decode(superset, errors="surrogateescape")
                return text.translate(_UNDEFINED_IN_WINDOWS_1252)
            try:
                return payload.decode(charset)
            except UnicodeDecodeError:
                pass
            if superset == "gbk":
                try:
                    return payload.decode("utf-8-sig")
                except UnicodeDecodeError:
                    pass
            return payload.decode(superset, errors="replace")
    if is_text and _is_ascii(charset or "us-ascii"):
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            try:
                return payload.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
    try:
        return part.get_content()
    except LookupError:
        # A charset label is only meaningful for text. Keep errors from unsupported
        # non-text content handlers visible rather than treating binary data as text.
        if part.get_content_maintype() != "text":
            raise
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            raise
        _, content = detect_file_encoding(file=payload)
        return content


def _unwrap_flowed_text(text: str, delete_space: bool) -> str:
    """Join the soft-wrapped lines of `text`, the content of a `format=flowed` part (RFC 3676).

    Mail programs such as Apple Mail and Thunderbird wrap a paragraph by ending each of its lines
    but the last with a space. That space belongs to the text, unless `delete_space` is True (the
    part says `delsp=yes`), when it was only added to mark the wrap, e.g. inside a long URL.

    A line is joined only to one with the same quote depth, the number of ">" it starts with, and
    the joined line keeps a single quote prefix. The "-- " above a signature is not a wrapped line.
    A blank line always ends the paragraph, even when the line before it ends with a space. A line
    of only spaces counts as blank, and so does a quoted line with no text, which loses its ">".
    """
    lines: list[list[str]] = []  # -- the pieces of each unwrapped line --
    open_depth: int | None = None  # -- quote depth of the last line when it's wrapped, or None --

    for raw_line in text.replace("\r\n", "\n").split("\n"):
        line = raw_line.lstrip(">")
        depth = len(raw_line) - len(line)
        # -- a line that starts with a space, ">" or "From " is sent with an extra leading space --
        line = line[1:] if line.startswith(" ") else line
        line = line if line.strip() else ""

        is_signature_separator = line == "-- "
        is_wrapped = line.endswith(" ") and not is_signature_separator
        content = line[:-1] if is_wrapped and delete_space else line

        if line and depth == open_depth and not is_signature_separator:
            lines[-1].append(content)
        else:
            lines.append([f"{'>' * depth} ", content] if depth and line else [content])

        open_depth = depth if is_wrapped else None

    return "\n".join("".join(pieces) for pieces in lines)


def _format_address(name: str, address: str) -> str:
    """Format `name` and `address` like `email.utils.formataddr()`, leaving non-ASCII text as is.

    `formataddr()` writes a non-ASCII display name as an RFC 2047 encoded-word, e.g.
    "=?utf-8?b?5byg5Lyf?=" for "张伟", and raises `UnicodeEncodeError` on a non-ASCII address,
    which RFC 6532 allows. ASCII names and addresses get the same result as `formataddr()`.
    """
    if not name:
        return address
    quotes = '"' if _SPECIALS_RE.search(name) else ""
    name = _ESCAPES_RE.sub(r"\\\g<0>", name)
    return f"{quotes}{name}{quotes} <{address}>"


def _format_addresses(headers: list[str]) -> list[str] | None:
    """The addresses in `headers`, formatted, or None when there are none.

    An empty group such as "undisclosed-recipients:;" holds no address, and `getaddresses()`
    reports it as `("", "")`, so entries without an address are dropped.
    """
    addrs = [
        _format_address(name, addr) for name, addr in email.utils.getaddresses(headers) if addr
    ]
    return addrs or None


@partition_runtime_telemetry("eml")
def partition_email(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    content_source: str = "text/html",
    metadata_filename: str | None = None,
    metadata_last_modified: str | None = None,
    process_attachments: bool = True,
    **kwargs: Any,
) -> list[Element]:
    """Partitions an .eml file into document elements.

    Args:
        filename: str path of the target file.
        file: A file-like object open for reading bytes (not str) e.g. --> open(filename, "rb").
            If seeking is unsupported, read from the current position to EOF. A read returning
            None instead of bytes raises ValueError; BlockingIOError propagates.
        content_source: The preferred message body. Many emails contain both a plain-text and an
            HTML version of the message body. By default, the HTML version will be used when
            available. Specifying "text/plain" will cause the plain-text version to be preferred.
            When the preferred version is not available or produces no elements after partitioning,
            the other version will be tried. A nonempty preferred version is returned without
            combining the MIME alternatives.
        metadata_filename: The file-path to use for metadata purposes. Useful when the target file
            is specified as a file-like object or when `filename` is a temporary file and the
            original file-path is known or a more meaningful file-path is desired.
        metadata_last_modified: The last-modified timestamp to be applied in metadata. Useful when
            a file-like object (which can have no last-modified date) target is used. The
            last-modified metadata is otherwise drawn from the filesystem when a path is provided.
        process_attachments: When True, also partition any attachments in the message after
            partitioning the message body. All document elements appear in the single returned
            element list. The filename of the attachment, when available, is used as the
            `filename` metadata value for elements arising from the attachment.

    Note that all global keyword arguments such as `unique_element_ids`, `language` and
    `chunking_strategy` can be used and will be passed along to the decorators that implement
    those functions. Further, any keyword arguments applicable to HTML will be passed along to the
    HTML partitioner when processing an HTML message body.

    HTML-only options, including `skip_headers_and_footers` and `skip_strikethrough`, do not filter
    the plain-text rendition. If HTML filtering leaves no elements, the plain-text fallback can
    include text from a removed header, footer or struck-through passage.
    """
    ctx = EmailPartitioningContext.load(
        file_path=filename,
        file=file,
        content_source=content_source,
        metadata_file_path=metadata_filename,
        metadata_last_modified=metadata_last_modified,
        process_attachments=process_attachments,
        kwargs=kwargs,
    )

    return list(_EmailPartitioner.iter_elements(ctx=ctx))


class EmailPartitioningContext:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    def __init__(
        self,
        file_path: str | None = None,
        file: IO[bytes] | None = None,
        content_source: str = "text/html",
        metadata_file_path: str | None = None,
        metadata_last_modified: str | None = None,
        process_attachments: bool = False,
        kwargs: dict[str, Any] = {},
    ):
        self._file_path = file_path
        self._file = file
        self._cannot_rewind = False
        self._content_source = content_source
        self._metadata_file_path = metadata_file_path
        self._metadata_last_modified = metadata_last_modified
        self._process_attachments = process_attachments
        self._kwargs = kwargs

    @classmethod
    def load(
        cls,
        file_path: str | None,
        file: IO[bytes] | None,
        content_source: str,
        metadata_file_path: str | None,
        metadata_last_modified: str | None,
        process_attachments: bool,
        kwargs: dict[str, Any],
    ) -> EmailPartitioningContext:
        """Construct and validate an instance."""
        return cls(
            file_path=file_path,
            file=file,
            content_source=content_source,
            metadata_file_path=metadata_file_path,
            metadata_last_modified=metadata_last_modified,
            process_attachments=process_attachments,
            kwargs=kwargs,
        )._validate()

    @cached_property
    def bcc_addresses(self) -> list[str] | None:
        """The "blind carbon-copy" Bcc: addresses of the message."""
        bccs = self.msg.get_all("Bcc")
        if not bccs:
            return None
        return _format_addresses(bccs)

    @cached_property
    def body_part(self) -> MIMEPart | None:
        """The message part containing the actual textual email message.

        This is as opposed to attachments or "related" parts like an image that appears in the
        message etc.
        """
        return self.msg.get_body(preferencelist=self.content_type_preference)

    @cached_property
    def cc_addresses(self) -> list[str] | None:
        """The "carbon-copy" Cc: addresses of the message."""
        ccs = self.msg.get_all("Cc")
        if not ccs:
            return None
        return _format_addresses(ccs)

    @cached_property
    def content_type_preference(self) -> tuple[str, ...]:
        """Whether to prefer HTML or plain-text body when message-body has both.

        The default order of preference is `("html", "plain")`. The order can be switched by
        specifying `"text/plain"` as the `content_source` arg value.
        """
        return ("plain", "html") if self._content_source == "text/plain" else ("html", "plain")

    @cached_property
    def email_metadata(self) -> ElementMetadata:
        """The email-specific metadata fields for this message.

        Suitable for use with `.metadata.update()` on the base metadata applied to message body
        elements by delegate partitioners for text and HTML.
        """
        return ElementMetadata(
            bcc_recipient=self.bcc_addresses,
            cc_recipient=self.cc_addresses,
            email_message_id=self.message_id,
            sent_from=[self.from_address] if self.from_address else None,
            sent_to=self.to_addresses,
            subject=self.subject,
        )

    @cached_property
    def from_address(self) -> str | None:
        """The address of the message sender."""
        froms = self.msg.get_all("From")
        if not froms:
            # -- this should never occur because the From: header is mandatory per RFC 5322 --
            return None
        formatted_addrs = _format_addresses(froms)
        return formatted_addrs[0] if formatted_addrs else None

    @cached_property
    def message_id(self) -> str | None:
        """The value of the Message-ID: header, when present."""
        raw_id = self.msg.get("Message-ID")
        if not raw_id:
            return None
        return raw_id.strip().strip("<>")

    @cached_property
    def metadata_file_path(self) -> str | None:
        """The best available file-path information for this email message.

        It's value is computed according to these rules, applied in order:

          - The `metadata_filename` arg value when one was provided to `partition_email()`.
          - The `file_path` value when one was provided.
          - None otherwise.

        This value is used as the `filename` metadata value for elements produced by partitioning
        the email message (but not those from its attachments).
        """
        return self._metadata_file_path or self._file_path or None

    @cached_property
    def metadata_last_modified(self) -> str | None:
        """The best available last-modified date for this message, as an ISO8601 string.

        It's value is computed according to these rules, applied in order:

          - The `metadata_last_modified` arg value when one was provided to `partition_email()`.
          - The date-time in the `Sent:` header of the message, when present.
          - The last-modified date recorded on the filesystem for `file_path` when it was provided.
          - None otherwise.

        This value is used as the `last_modified` metadata value for all elements produced by
        partitioning this email message, including any attachments.
        """
        return self._metadata_last_modified or self._sent_date or self._filesystem_last_modified

    @cached_property
    def msg(self) -> EmailMessage:
        """The Python stdlib `email.message.EmailMessage` object parsed from the EML file.

        A UTF-8 BOM, which some Windows programs write at the start of a text file, is skipped. The
        parser takes it for the start of the body, so all headers would become body text.
        """
        if self._file_path is not None:
            with open(self._file_path, "rb") as f:
                if f.peek(len(codecs.BOM_UTF8)).startswith(codecs.BOM_UTF8):
                    f.read(len(codecs.BOM_UTF8))
                return cast(EmailMessage, email.message_from_binary_file(f, policy=_EMAIL_POLICY))

        assert self._file is not None

        if self._cannot_rewind:
            # A non-blocking pipe can return a prefix before the writer has finished.
            with io.BytesIO() as data:
                while True:
                    chunk = cast("bytes | None", self._file.read(1024 * 1024))
                    if chunk is None:
                        raise ValueError("file cannot be read to its end: a read would block")
                    if not chunk:
                        break
                    data.write(chunk)
                file_bytes = data.getvalue()
        else:
            file_bytes = self._file.read()

        file_bytes = file_bytes.removeprefix(codecs.BOM_UTF8)
        return cast(EmailMessage, email.message_from_bytes(file_bytes, policy=_EMAIL_POLICY))

    @cached_property
    def partitioning_kwargs(self) -> dict[str, Any]:
        """The "extra" keyword arguments received by `partition_email()`.

        These are passed along to delegate partitioners which extract keyword args like
        `chunking_strategy` etc. in their decorators to control metadata behaviors, etc.
        """
        return self._kwargs

    @cached_property
    def process_attachments(self) -> bool:
        """When True, partition attachments in addition to the email message body.

        Any attachment having file-format that cannot be partitioned by unstructured is silently
        skipped.
        """
        return self._process_attachments

    @cached_property
    def subject(self) -> str | None:
        """The value of the Subject: header, when present."""
        subject = self.msg.get("Subject")
        if not subject:
            return None
        return subject

    @cached_property
    def to_addresses(self) -> list[str] | None:
        """The To: addresses of the message."""
        tos = self.msg.get_all("To")
        if not tos:
            return None
        return _format_addresses(tos)

    @cached_property
    def _filesystem_last_modified(self) -> str | None:
        """Last-modified retrieved from filesystem when a file-path was provided, None otherwise."""
        return get_last_modified_date(self._file_path) if self._file_path else None

    @cached_property
    def _sent_date(self) -> str | None:
        """ISO-8601 str representation of message sent-date, if available."""
        try:
            date_str = self.msg.get("Date")
            if not date_str:
                return None
            sent_date = parser.parse(date_str)
            return sent_date.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        except (parser.ParserError, TypeError, ValueError, OverflowError):
            return None

    def _validate(self) -> EmailPartitioningContext:
        """Raise on first invalid option, return self otherwise."""
        if not self._file_path and not self._file:
            raise ValueError(
                "no document specified; either a `filename` or `file` argument must be provided."
            )

        if self._file:
            if not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
                self._file.read(0), bytes
            ):
                raise ValueError("file object must be opened in binary mode")
            # -- attempt the rewind even if seekable() reports False: custom adapters can
            # -- support seek() without overriding IOBase.seekable() --
            try:
                self._file.seek(0)
            except io.UnsupportedOperation:
                self._cannot_rewind = True
            except OSError as exc:
                if exc.errno != errno.ESPIPE:
                    raise
                self._cannot_rewind = True

        if self._content_source not in VALID_CONTENT_SOURCES:
            raise ValueError(
                f"{repr(self._content_source)} is not a valid value for content_source;"
                f" must be one of: {VALID_CONTENT_SOURCES}",
            )

        return self


class _EmailPartitioner:
    """Encapsulates the partitioning logic for email documents."""

    def __init__(self, ctx: EmailPartitioningContext):
        self._ctx = ctx

    @classmethod
    def iter_elements(cls, ctx: EmailPartitioningContext) -> Iterator[Element]:
        """Generate the document elements for the email described by `ctx`."""
        return cls(ctx=ctx)._iter_elements()

    def _iter_elements(self) -> Iterator[Element]:
        """Generate the document elements for the email described in the partitioning context.

        This optionally includes elements generated by partitioning any partitionable attachments
        in the message as well.
        """
        for e in self._iter_email_body_elements():
            e.metadata.update(self._ctx.email_metadata)
            yield e

        if not self._ctx.process_attachments:
            return

        for attachment in self._ctx.msg.iter_attachments():
            yield from _AttachmentPartitioner.iter_elements(attachment, self._ctx)

    def _iter_email_body_elements(self) -> Iterator[Element]:
        """Generate document elements from the email body."""
        body_part = self._ctx.body_part

        # -- it's possible to have no body part; that translates to zero elements --
        if body_part is None:
            return

        elements = self._iter_body_part_elements(body_part)
        first_element = next(elements, None)
        if first_element is not None:
            yield first_element
            yield from elements
            return

        # An empty preferred alternative must not hide a usable rendition of the message.
        # get_body still excludes attachment parts when selecting the fallback.
        other_type = "plain" if body_part.get_content_type() == "text/html" else "html"
        alternative = self._ctx.msg.get_body(preferencelist=(other_type,))
        if alternative is not None and alternative is not body_part:
            yield from self._iter_body_part_elements(alternative)

    def _iter_body_part_elements(self, body_part: MIMEPart) -> Iterator[Element]:
        """Partition one selected text body without duplicating MIME alternatives."""
        content_type = body_part.get_content_type()
        content = _part_content(body_part)
        assert isinstance(content, str)

        if content_type == "text/html":
            yield from partition_html(
                text=content,
                metadata_filename=self._ctx.metadata_file_path,
                metadata_file_type=FileType.EML,
                metadata_last_modified=self._ctx.metadata_last_modified,
                **self._ctx.partitioning_kwargs,
            )
        else:
            partitioning_kwargs = self._ctx.partitioning_kwargs
            if str(body_part.get_param("format", "")).lower() == "flowed":
                delete_space = str(body_part.get_param("delsp", "")).lower() == "yes"
                content = _unwrap_flowed_text(content, delete_space)
                # -- each line break left is a real one, so don't group lines into paragraphs --
                if partitioning_kwargs.get("paragraph_grouper") is None:
                    partitioning_kwargs = {**partitioning_kwargs, "paragraph_grouper": False}
            yield from partition_text(
                text=content,
                metadata_filename=self._ctx.metadata_file_path,
                metadata_file_type=FileType.EML,
                metadata_last_modified=self._ctx.metadata_last_modified,
                **partitioning_kwargs,
            )


class _AttachmentPartitioner:
    """Partitions an attachment to a MSG file."""

    def __init__(self, attachment: EmailMessage, ctx: EmailPartitioningContext):
        self._attachment = attachment
        self._ctx = ctx

    @classmethod
    def iter_elements(
        cls, attachment: EmailMessage, ctx: EmailPartitioningContext
    ) -> Iterator[Element]:
        """Partition an attachment MIME-part from a MIME email message (.eml file)."""
        return cls(attachment, ctx)._iter_elements()

    def _iter_elements(self) -> Iterator[Element]:
        """Partition the byte-stream in the attachment MIME-part into elements.

        Generates zero elements if the attachment is not partitionable.
        """
        # -- `auto.partition()` imports this module, so we need to defer the import to here to
        # -- avoid a circular import.
        from unstructured.partition.auto import partition

        partitioning_kwargs = self._ctx.partitioning_kwargs
        # -- a `message/rfc822` part is an email whatever its first header is; libmagic reports
        # -- e.g. a message starting with "MIME-Version:" as "text/plain" --
        if (
            self._attachment.get_content_type() == "message/rfc822"
            or self._decoded_message_bytes is not None
        ):
            partitioning_kwargs = {**partitioning_kwargs, "content_type": "message/rfc822"}

        def partition_bytes(file_bytes: bytes, **kwargs: Any) -> list[Element]:
            return partition(
                file=io.BytesIO(file_bytes),
                metadata_filename=self._attachment_file_name,
                metadata_last_modified=self._ctx.metadata_last_modified,
                **{**partitioning_kwargs, **kwargs},
            )

        # -- partition the attachment --
        try:
            raw_text = self._undeclared_text
            if raw_text is None:
                elements = partition_bytes(self._file_bytes)
            else:
                payload, encoding = raw_text
                # -- These bytes may be in an encoding that is not the one the caller specified,
                # -- cannot be detected or is not valid in the document format, or their file-type
                # -- may not be recognized. Then partition the text with U+FFFD in place of each
                # -- byte that is not ASCII, which is always valid UTF-8. An error that has another
                # -- cause is raised again by this second attempt. --
                try:
                    elements = partition_bytes(payload, encoding=encoding)
                except MemoryError:
                    raise
                except Exception:
                    logger.debug(
                        "Partitioning attachment %s from its text, not its original bytes",
                        self._attachment_file_name,
                        exc_info=True,
                    )
                    # -- Without libmagic or a filename even the recovered plain text can be
                    # -- unrecognizable. Keep the part's type for this retry only. --
                    if (
                        not self._attachment_file_name
                        and self._attachment.get_content_type() == "text/plain"
                    ):
                        elements = partition_bytes(
                            self._file_bytes, encoding="utf-8", content_type="text/plain"
                        )
                    else:
                        elements = partition_bytes(self._file_bytes, encoding="utf-8")
        except BaseException as e:
            if not isinstance(e, EXPECTED_ATTACHMENT_ERRORS):
                raise
            logger.warning(
                "Skipping attachment %s: %s",
                self._attachment_file_name,
                f"{type(e).__name__}: {e}",
            )
            return

        attachment_id = new_attachment_id()
        for e in elements:
            # Preserve nested attachments' immediate parent, including an unknown name.
            if not is_attachment_element(e):
                e.metadata.attached_to_filename = self._attached_to_filename
                mark_as_attachment_element(e, attachment_id)
            # -- the sender controls an attachment's content, e.g. an element JSON file, so it
            # -- must not set where the message came from or who may read it. This covers the
            # -- element's own metadata only, not the elements inside `orig_elements` --
            e.metadata.url = None
            e.metadata.data_source = self._ctx.partitioning_kwargs.get("data_source_metadata")
            yield e

    @cached_property
    def _attached_to_filename(self) -> str | None:
        """The file-name (no path) of the message. `None` if not available."""
        file_path = self._ctx.metadata_file_path
        if file_path is None:
            return None
        return os.path.basename(file_path)

    @cached_property
    def _attachment_file_name(self) -> str | None:
        """The original name of the attached file, `None` if not present in the MIME part."""
        return self._attachment.get_filename()

    @staticmethod
    def _base64_message_child(part: Message) -> Message | None:
        """Python leaves the Base64 text of an attached email in a headerless child."""
        if (
            part.get_content_type() not in ("message/global", "message/rfc822")
            or part.get("Content-Transfer-Encoding", "").strip().lower() != "base64"
            or not part.is_multipart()
        ):
            return None

        child = part.get_payload(0)
        return child if isinstance(child, Message) and not child.keys() else None

    @cached_property
    def _decoded_message_bytes(self) -> bytes | None:
        """Decoded bytes of a Base64-wrapped email, if valid."""
        child = self._base64_message_child(self._attachment)
        if child is None:
            return None
        payload = child.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return None
        try:
            return base64.b64decode(payload.translate(None, b" \t\n\r\v\f"), validate=True)
        except ValueError:
            return None

    @cached_property
    def _file_bytes(self) -> bytes:
        """The bytes of the attached file."""
        # -- `email.contentmanager` has no `get_content()` handler registered for any
        # -- `multipart/*` content-type (handlers exist for text/*, application/*, image/*,
        # -- message/rfc822, etc., but multipart sub-parts are normally consumed via
        # -- `.iter_parts()`, not `.get_content()`). A multipart sub-part can still appear as an
        # -- "attachment" though, e.g. a PGP/MIME-signed forwarded message (`multipart/signed`)
        # -- nested inside a `multipart/mixed` envelope. Fall back to the part's raw serialized
        # -- bytes in that case rather than letting `get_content()` raise `KeyError`.
        if self._attachment.get_content_type().startswith("multipart/"):
            return self._serialized_multipart_bytes

        if self._decoded_message_bytes is not None:
            return self._decoded_message_bytes

        content = _part_content(self._attachment)

        if isinstance(content, str):
            return content.encode("utf-8")

        # -- a `message/rfc822` part (a message forwarded as an attachment, a returned message in a
        # -- bounce, each part of a `multipart/digest`) gets the enclosed message, not bytes --
        if isinstance(content, Message):
            return self._serialize_message(content)

        assert isinstance(content, bytes)
        return content

    @cached_property
    def _undeclared_text(self) -> tuple[bytes, str | None] | None:
        """Original attachment bytes paired with an encoding, or None to use the MIME text.

        A text file is often attached without a `charset`, which makes it US-ASCII by default, and
        `_part_content()` can only replace its other bytes with U+FFFD when they are not UTF-8.
        Pass a verified declaration to the partitioner. Detecting the encoding again can pick
        up an unrelated charset in a script or miss a declaration split across lines. A pair
        with no encoding leaves detection to the partitioner.

        `None` for any other attachment, and for one whose encoding could only be guessed from too
        few bytes. U+FFFD is better there than a wrong guess, which can remove ASCII letters too.
        """
        if self._attachment.get_content_maintype() != "text":
            return None
        if not _is_ascii(self._attachment.get_content_charset("us-ascii")):
            return None
        payload = self._attachment.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return None
        try:
            payload.decode("utf-8")
            return None
        except UnicodeDecodeError:
            pass

        if encoding := self._ctx.partitioning_kwargs.get("encoding"):
            return payload, encoding
        if payload.startswith(_BOMS):
            return payload, None
        if encoding := _declared_encoding(payload, self._attachment.get_content_subtype()):
            return payload, encoding
        if len({byte for byte in payload if byte > 0x7F}) >= _MIN_DISTINCT_NON_ASCII_BYTES:
            return payload, None
        return None

    @staticmethod
    def _serialize_message(message: Message) -> bytes:
        """Serialized bytes of `message`, the email enclosed in a `message/rfc822` attachment.

        `as_bytes()` writes the body of each part as is, except that it rewrites each CR in it,
        alone or in a CRLF, as LF. Unless the part is in Base64, which ignores line breaks, that
        corrupts binary data such as a PNG image, whatever the Content-Transfer-Encoding says
        ("binary", "8bit", or none, i.e. "7bit"). So re-encode each part whose decoded bytes hold a
        CR in Base64, from those bytes, on a *copy* first; `message` belongs to the parsed email
        and is left as is. Each part then reaches its partitioner with the same bytes as when the
        enclosed email is partitioned on its own.
        """
        enclosed = copy.deepcopy(message)
        base64_child = None
        for part in enclosed.walk():
            if part.is_multipart():
                base64_child = _AttachmentPartitioner._base64_message_child(part)
                continue
            if part is base64_child:
                continue
            # -- the same test for Base64 that `get_payload(decode=True)` makes --
            if str(part.get("Content-Transfer-Encoding", "")).lower() == "base64":
                continue
            data = part.get_payload(decode=True)
            if not data or b"\r" not in data:
                continue
            del part["Content-Transfer-Encoding"]
            part.set_payload(data)
            email.encoders.encode_base64(part)
        return enclosed.as_bytes()

    @cached_property
    def _serialized_multipart_bytes(self) -> bytes:
        """Raw serialized bytes of a `multipart/*` attachment, re-parseable as a document.

        `EmailMessage.get_body()` skips any candidate part -- including a `multipart/*` root
        message -- whose own `Content-Disposition` is "attachment". This MIME part carries
        exactly that header (that's how it surfaced as an attachment via `iter_attachments()`
        in the first place), so serializing it verbatim and re-parsing it as the root of a new
        message would make `partition_email()` find no body at all. Strip that header on a
        *copy* before serializing -- `self._attachment` itself is left untouched since
        `_attachment_file_name` still needs its original `Content-Disposition` filename param.
        """
        part = copy.deepcopy(self._attachment)
        del part["Content-Disposition"]
        return part.as_bytes()
