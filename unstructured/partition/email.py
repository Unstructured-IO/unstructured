"""Provides `partition_email()` function.

Suitable for use with `.eml` files, which can be exported from many email clients.
"""

from __future__ import annotations

import codecs
import copy
import datetime as dt
import email
import email.encoders
import email.policy
import email.utils
import errno
import io
import os
import re
from dataclasses import dataclass, field, replace
from email.message import EmailMessage, Message, MIMEPart
from functools import cached_property
from itertools import zip_longest
from typing import IO, Any, Final, Iterator, cast

from dateutil import parser

from unstructured.documents.elements import Element, ElementMetadata
from unstructured.file_utils.encoding import detect_file_encoding
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common import EXPECTED_ATTACHMENT_ERRORS
from unstructured.partition.common.metadata import (
    get_last_modified_date,
    is_attachment_element,
    mark_as_attachment_element,
)
from unstructured.partition.html import partition_html
from unstructured.partition.text import partition_text
from unstructured.telemetry import partition_runtime_telemetry

VALID_CONTENT_SOURCES: Final[tuple[str, ...]] = ("text/html", "text/plain")

# -- the characters for which `email.utils.formataddr()` quotes a display name, and those it then
# -- escapes with a backslash --
_SPECIALS_RE: Final[re.Pattern[str]] = re.compile(r'[][\\()<>@,:;".]')
_ESCAPES_RE: Final[re.Pattern[str]] = re.compile(r'[\\"]')


def _is_euc_kr(charset: str) -> bool:
    """Whether Python reads the charset label `charset` as the strict EUC-KR codec."""
    try:
        return codecs.lookup(charset).name == "euc_kr"
    except LookupError:
        return False


def _is_ascii(charset: str) -> bool:
    """Whether Python reads the charset label `charset` as US-ASCII."""
    try:
        return codecs.lookup(charset).name == "ascii"
    except LookupError:
        return False


def _part_content(part: MIMEPart) -> str | bytes | Message:
    """Read MIME content, detecting text encoding if its charset name is unknown.

    Korean mail clients label text written in code page 949 as `ks_c_5601-1987` or `euc-kr`.
    Python reads those labels as strict EUC-KR (KS X 1001), which lacks most Hangul syllables
    (8,822 of 11,172, such as "똠" or "뷁"), so each of them became U+FFFD. Such text is decoded
    as EUC-KR when it is valid EUC-KR, as before, and otherwise as cp949, its superset, the way
    browsers read these labels.

    A text part that declares no charset is US-ASCII (RFC 2045), so Python replaces each other byte
    in it with U+FFFD. Mail programs do leave out the charset of UTF-8 text, of a CSV attachment in
    particular, so such text is read as UTF-8, of which US-ASCII is a subset, when it is valid
    UTF-8. Other encodings cannot be told apart reliably, so their bytes are still replaced.
    """
    charset = part.get_content_charset()
    if part.get_content_maintype() == "text" and charset and _is_euc_kr(charset):
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            try:
                return payload.decode("euc_kr")
            except UnicodeDecodeError:
                return payload.decode("cp949", errors="replace")
    if part.get_content_maintype() == "text" and _is_ascii(charset or "us-ascii"):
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
    of only spaces counts as blank.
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
            lines.append([f"{'>' * depth} ", content] if depth else [content])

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
            Within multipart/alternative, try renditions in preference order until one produces
            elements. Within multipart/mixed, read anonymous body fragments in MIME order, except
            that neighboring plain-text and HTML parts with the same text are read once.
            When the message has an anonymous body, a separate group of named text renditions
            represents one attached document. Its first usable rendition supplies the filename.
            A named primary can supply the body when the message has no anonymous body part.
            A named mixed sibling used as its fallback appears once as body content.
        metadata_filename: The file-path to use for metadata purposes. Useful when the target file
            is specified as a file-like object or when `filename` is a temporary file and the
            original file-path is known or a more meaningful file-path is desired.
        metadata_last_modified: The last-modified timestamp to be applied in metadata. Useful when
            a file-like object (which can have no last-modified date) target is used. The
            last-modified metadata is otherwise drawn from the filesystem when a path is provided.
        process_attachments: When True, also partition any attachments in the message after
            partitioning the message body. All document elements appear in the single returned
            element list. The filename of the attachment, when available, is used as the
            `filename` metadata value for elements arising from the attachment. For a file
            inside a forwarded message, `attached_to_filename` is the filename of that
            message, or None when that message has no filename.

    Note that all global keyword arguments such as `unique_element_ids`, `language` and
    `chunking_strategy` can be used and will be passed along to the decorators that implement
    those functions. Further, any keyword arguments applicable to HTML will be passed along to the
    HTML partitioner when processing an HTML message body.

    HTML-only options, including `skip_headers_and_footers`, do not filter the plain-text rendition.
    If HTML filtering leaves no elements, a plain-text fallback can return text that was present in
    the removed HTML header or footer.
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
    def parts(self) -> _MessageParts:
        return _MessagePlanner(self.content_type_preference).from_body_root(
            self.msg, is_message_root=True
        )

    @property
    def body_parts(self) -> list[MIMEPart]:
        return list(self.parts.preferred_body_parts())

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
        """The Python stdlib `email.message.EmailMessage` object parsed from the EML file."""
        if self._file_path is not None:
            with open(self._file_path, "rb") as f:
                return cast(
                    EmailMessage, email.message_from_binary_file(f, policy=email.policy.default)
                )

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

        return cast(EmailMessage, email.message_from_bytes(file_bytes, policy=email.policy.default))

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

    def __init__(self, ctx: EmailPartitioningContext, consumed_files: set[MIMEPart] | None = None):
        self._ctx = ctx
        self._consumed_files = consumed_files if consumed_files is not None else set[MIMEPart]()
        self._seen_ids: set[str] = set()
        self._part_elements: dict[MIMEPart, list[Element]] = {}

    @classmethod
    def iter_elements(cls, ctx: EmailPartitioningContext) -> Iterator[Element]:
        """Generate the document elements for the email described by `ctx`."""
        return cls(ctx=ctx)._iter_elements()

    def _iter_elements(self) -> Iterator[Element]:
        """Generate the document elements for the email described in the partitioning context.

        This optionally includes elements generated by partitioning any partitionable attachments
        in the message as well.
        """
        yield from self._iter_email_body_elements()
        if self._ctx.process_attachments:
            for renditions in self._ctx.parts.attachments:
                for attachment in renditions:
                    if attachment.part in self._consumed_files:
                        continue
                    elements = list(
                        _AttachmentPartitioner.iter_elements(
                            attachment, self._ctx, self._consumed_files
                        )
                    )
                    if elements:
                        yield from self._elements_with_unique_ids(elements)
                        break

    def _elements_with_unique_ids(self, elements: list[Element]) -> Iterator[Element]:
        if not self._ctx.partitioning_kwargs.get("unique_element_ids"):
            _resolve_part_id_collisions(elements, self._seen_ids)
        yield from elements

    def _iter_email_body_elements(self) -> Iterator[Element]:
        yield from self.iter_body(self._ctx.parts)

    def iter_body(self, parts: _MessageParts) -> Iterator[Element]:
        repeated: MIMEPart | None = None
        for fragment, following in zip_longest(parts.body, parts.body[1:]):
            if isinstance(fragment, MIMEPart):
                if fragment is repeated:
                    continue
                if isinstance(following, MIMEPart) and self._is_same_text(fragment, following):
                    if following.get_content_subtype() == self._ctx.content_type_preference[0]:
                        continue
                    repeated = following
                yield from self._iter_body_part_elements(fragment)
                continue
            assert fragment is not None
            # A mixed rendition can begin with an empty fragment and still contain text.
            for choice in fragment.choices:
                elements = self.iter_body(choice)
                first = next(elements, None)
                if first is not None:
                    if choice is fragment.choices[-1]:
                        self._consumed_files.update(fragment.fallback_files)
                    yield first
                    yield from elements
                    break

    def _is_same_text(self, part: MIMEPart, other: MIMEPart) -> bool:
        """Whether two neighboring parts are the plain-text and HTML versions of the same text.

        Some mailers put both versions directly in a `multipart/mixed` rather than in a
        `multipart/alternative`. Only an exact match, ignoring whitespace, counts, so that no text
        is lost.
        """
        if part.get_content_type() == other.get_content_type():
            return False
        text, other_text = (
            "".join("".join(e.text.split()) for e in self._partition_body_part(p))
            for p in (part, other)
        )
        return text == other_text

    def _iter_body_part_elements(self, body_part: MIMEPart) -> Iterator[Element]:
        """Partition a single body fragment and apply the enclosing message metadata."""
        elements = self._partition_body_part(body_part)
        for element in elements:
            element.metadata.update(self._ctx.email_metadata)
        yield from self._elements_with_unique_ids(elements)

    def _partition_body_part(self, body_part: MIMEPart) -> list[Element]:
        """The elements of a single body fragment, partitioned once however often it's read."""
        if body_part in self._part_elements:
            return self._part_elements[body_part]

        content_type = body_part.get_content_type()
        content = _part_content(body_part)
        assert isinstance(content, str)

        if content_type == "text/html":
            elements = partition_html(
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
                partitioning_kwargs = {"paragraph_grouper": False, **partitioning_kwargs}
            elements = partition_text(
                text=content,
                metadata_filename=self._ctx.metadata_file_path,
                metadata_file_type=FileType.EML,
                metadata_last_modified=self._ctx.metadata_last_modified,
                **partitioning_kwargs,
            )
        self._part_elements[body_part] = elements
        return elements


def _resolve_part_id_collisions(elements: list[Element], seen_ids: set[str]) -> None:
    """Keep a delegate's IDs unless a previous MIME part already used them."""
    part_ids = {e.id for e in elements}
    collisions = part_ids.intersection(seen_ids)
    if collisions:
        replacements: dict[str, str] = {}
        # Delegates use nonnegative positions. Negative positions keep replacements
        # separate while using the same deterministic ID algorithm.
        position = -len(seen_ids)
        for e in elements:
            original = e.id
            if original not in collisions:
                continue
            while True:
                replacement = e.id_to_hash(position)
                position -= 1
                if replacement not in seen_ids and replacement not in part_ids:
                    break
            replacements[original] = replacement
            seen_ids.add(replacement)
        for e in elements:
            parent = e.metadata.parent_id
            if parent is not None and parent in replacements:
                e.metadata.parent_id = replacements[parent]
    seen_ids.update(part_ids)


class _AttachmentPartitioner:
    """Partition a MIME attachment and record which message owns its elements."""

    def __init__(self, attachment: MIMEPart, ctx: EmailPartitioningContext):
        self._attachment = attachment
        self._ctx = ctx

    @classmethod
    def iter_elements(
        cls, rendition: _FileRendition, ctx: EmailPartitioningContext, consumed_files: set[MIMEPart]
    ) -> Iterator[Element]:
        partitioner = cls(rendition.part, ctx)
        try:
            # A failed rendition must not consume any of its files.
            used_in_body: set[MIMEPart] = set()
            elements = partitioner._partition_rendition(rendition.body, used_in_body)
            if elements:
                consumed_files.update(used_in_body)
        except EXPECTED_ATTACHMENT_ERRORS as error:
            logger.warning(
                "Skipping attachment %s: %s",
                partitioner._attachment_file_name,
                f"{type(error).__name__}: {error}",
            )
            return
        # A compound promoted into the body no longer owns its independent enclosures.
        owner_filename = next(
            (
                os.path.basename(name)
                for owner in rendition.owners
                if owner not in consumed_files and (name := owner.get_filename())
            ),
            partitioner._attached_to_filename,
        )
        for element in elements:
            # Preserve nested attachments' immediate parent, including an unknown name.
            if not is_attachment_element(element):
                element.metadata.attached_to_filename = owner_filename
                mark_as_attachment_element(element)
            yield element

    def _partition_rendition(
        self, body: _MessageParts | None, consumed_files: set[MIMEPart]
    ) -> list[Element]:
        if body is not None:
            # Its enclosures are separate files, regardless of which body rendition succeeds.
            enclosed = EmailPartitioningContext(
                metadata_file_path=self._attachment_file_name,
                metadata_last_modified=self._ctx.metadata_last_modified,
                kwargs=self._ctx.partitioning_kwargs,
            )
            enclosed.msg = cast(EmailMessage, self._attachment)
            return list(_EmailPartitioner(enclosed, consumed_files).iter_body(body))

        # -- `auto.partition()` imports this module, so we need to defer the import to here to
        # -- avoid a circular import.
        from unstructured.partition.auto import partition

        file = io.BytesIO(self._file_bytes)

        partitioning_kwargs: dict[str, Any] = self._ctx.partitioning_kwargs
        # -- a `message/rfc822` part is an email whatever its first header is; libmagic reports
        # -- e.g. a message starting with "MIME-Version:" as "text/plain" --
        if self._attachment.get_content_type() == "message/rfc822":
            partitioning_kwargs = {**partitioning_kwargs, "content_type": "message/rfc822"}

        return partition(
            file=file,
            metadata_filename=self._attachment_file_name,
            metadata_last_modified=self._ctx.metadata_last_modified,
            **partitioning_kwargs,
        )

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

        content = _part_content(self._attachment)

        if isinstance(content, str):
            return content.encode("utf-8")

        # -- a `message/rfc822` part (a message forwarded as an attachment, a returned message in a
        # -- bounce, each part of a `multipart/digest`) gets the enclosed message, not bytes --
        if isinstance(content, Message):
            return self._serialize_message(content)

        assert isinstance(content, bytes)
        return content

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
        for part in enclosed.walk():
            if part.is_multipart():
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


@dataclass
class _BodyAlternatives:
    """Renditions of the same content, in preference order."""

    choices: list[_MessageParts]
    # A named mixed sibling remains a file unless it supplies the fallback body.
    fallback_files: frozenset[MIMEPart] = frozenset()


@dataclass(eq=False)
class _FileRendition:
    part: MIMEPart
    # Named compound documents have a body plan separate from their enclosures.
    body: _MessageParts | None = None
    owners: tuple[MIMEPart, ...] = ()


# Each attachment can have several MIME renditions of the same file.
_AttachmentRenditions = tuple[_FileRendition, ...]


@dataclass
class _NamedRendition:
    part: MIMEPart
    choice: _MessageParts
    file: _AttachmentRenditions
    primary: MIMEPart


@dataclass
class _MessageParts:
    """Body fragments and attachments of one message, each in MIME order."""

    body: list[MIMEPart | _BodyAlternatives] = field(
        default_factory=list[MIMEPart | _BodyAlternatives]
    )
    attachments: list[_AttachmentRenditions] = field(default_factory=list[_AttachmentRenditions])

    # The file representing this entity, when it has a name but no anonymous body.
    # A parent alternative can select it once among other renditions of the same file.
    rendition_file: _AttachmentRenditions | None = None

    def includes_body(self, candidate: MIMEPart) -> bool:
        """Whether this part can supply body content after filename classification."""
        pending: list[_MessageParts] = [self]
        visited: set[int] = set()
        while pending:
            plan = pending.pop()
            if id(plan) in visited:
                continue
            visited.add(id(plan))
            for fragment in plan.body:
                if fragment is candidate:
                    return True
                if isinstance(fragment, _BodyAlternatives):
                    pending.extend(fragment.choices)
        return False

    def preferred_body_parts(self) -> Iterator[MIMEPart]:
        for fragment in self.body:
            if isinstance(fragment, MIMEPart):
                yield fragment
            else:
                yield from fragment.choices[0].preferred_body_parts()


_Preference = tuple[str, ...]
_PrimaryCache = dict[tuple[MIMEPart, _Preference], MIMEPart | None]
_PlanCache = dict[tuple[MIMEPart, _Preference, bool, MIMEPart | None], _MessageParts]


@dataclass(frozen=True)
class _MessagePlanner:
    """Classify each MIME subtree once per preference and body role within one message."""

    _preference: _Preference
    _primaries: _PrimaryCache = field(default_factory=_PrimaryCache)
    _plans: _PlanCache = field(default_factory=_PlanCache)

    def _primary(self, part: MIMEPart, preference: _Preference | None = None) -> MIMEPart | None:
        preference = preference or self._preference
        key = (part, preference)
        if key not in self._primaries:
            self._primaries[key] = part.get_body(preferencelist=preference)
        return self._primaries[key]

    def _is_named_file(self, part: MIMEPart, named_primary: MIMEPart | None) -> bool:
        return bool(part.get_filename()) and (
            named_primary is None or self._primary(part) is not named_primary
        )

    def _from_named_file(self, part: MIMEPart) -> _MessageParts:
        """Keep a named compound rendition's enclosures independent of body selection."""
        if part.get_content_maintype() != "multipart" or self._primary(part) is None:
            file = (_FileRendition(part),)
            return _MessageParts(attachments=[file], rendition_file=file)

        document = self.from_body_root(part)
        file = (_FileRendition(part, body=document),)
        enclosures = [
            tuple(replace(item, owners=(*item.owners, part)) for item in group)
            for group in document.attachments
        ]
        return _MessageParts(attachments=[file, *enclosures], rendition_file=file)

    def from_body_root(self, part: MIMEPart, *, is_message_root: bool = False) -> _MessageParts:
        """Select body content within an email or an explicitly designated related root."""
        parts = self.from_message(part, is_message_root=is_message_root)
        if parts.body:
            return parts
        primary = self._primary(part)
        if primary is None:
            return parts
        promoted = self.from_message(part, is_message_root=is_message_root, named_primary=primary)
        if not promoted.attachments:
            return promoted

        # With no anonymous body, main can retry the other text subtype. A mixed
        # sibling is still an independent file when the preferred body succeeds.
        reverse = replace(self, _preference=self._preference[::-1])
        fallback = reverse._primary(part)
        if fallback is None or fallback is primary:
            return promoted
        original_files = {item.part for group in promoted.attachments for item in group}
        if not any(
            file.get_filename() and reverse._primary(file) is fallback for file in original_files
        ):
            return promoted
        alternate = reverse.from_message(
            part, is_message_root=is_message_root, named_primary=fallback
        )
        if not alternate.body:
            return promoted
        # Compare the complete classifications: promoting a compound can also promote
        # named descendants previously queued as its files. Other enclosures remain files.
        remaining_files = {item.part for group in alternate.attachments for item in group}
        consumed = original_files - remaining_files
        return replace(
            promoted, body=[_BodyAlternatives([promoted, alternate], frozenset(consumed))]
        )

    def from_message(
        self,
        part: MIMEPart,
        *,
        is_message_root: bool = False,
        named_primary: MIMEPart | None = None,
    ) -> _MessageParts:
        # The only named body that this subtree can inherit is its preferred body.
        if named_primary is not None and self._primary(part) is not named_primary:
            named_primary = None
        key = (part, self._preference, is_message_root, named_primary)
        if key not in self._plans:
            self._plans[key] = self._classify(part, is_message_root, named_primary)
        return self._plans[key]

    def _classify(
        self, part: MIMEPart, is_message_root: bool, named_primary: MIMEPart | None
    ) -> _MessageParts:
        content_type = part.get_content_type()
        if part.is_attachment():
            return _MessageParts(
                attachments=[(_FileRendition(child),) for child in part.iter_attachments()]
            )
        if content_type == "multipart/mixed":
            parts = _MessageParts()
            for child in part.iter_parts():
                # Keep a named primary body when it is the only body available.
                if child.is_attachment() or (
                    child.get_content_type() not in VALID_CONTENT_SOURCES
                    and child.get_content_maintype() != "multipart"
                ):
                    parts.attachments.append((_FileRendition(child),))
                    continue
                if self._is_named_file(child, named_primary):
                    parts.attachments.extend(self._from_named_file(child).attachments)
                    continue
                child_parts = self.from_message(child, named_primary=named_primary)
                parts.body.extend(child_parts.body)
                parts.attachments.extend(child_parts.attachments)
            if not parts.body:
                # A mixed rendition can contain its named document plus independent files.
                primary = self._primary(part)
                if primary is not None:
                    parts.rendition_file = next(
                        (
                            files
                            for files in parts.attachments
                            if any(
                                file.part.get_filename() and self._primary(file.part) is primary
                                for file in files
                            )
                        ),
                        None,
                    )
            return parts

        if content_type == "multipart/alternative":
            return self._from_alternative(part, named_primary)

        if part.get_content_maintype() != "multipart":
            return _MessageParts(body=[part] if part is self._primary(part) else [])
        if content_type == "multipart/related":
            return self._from_related(part, is_message_root)
        return self._from_other_multipart(part, named_primary)

    def _from_related(self, part: MIMEPart, is_message_root: bool) -> _MessageParts:
        attachments = set(part.iter_attachments())
        parts = _MessageParts()
        for child in part.iter_parts():
            if child not in attachments and not child.is_attachment():
                # The designated rendering root can itself contain files.
                selected = self.from_body_root(child)
                parts.rendition_file = selected.rendition_file
                parts.body.extend(selected.body)
                parts.attachments.extend(selected.attachments)
            elif child.is_attachment() or (
                child in attachments
                and (is_message_root or (child.get_filename() and not child["Content-ID"]))
            ):
                parts.attachments.append((_FileRendition(child),))
        return parts

    def _from_other_multipart(
        self, part: MIMEPart, named_primary: MIMEPart | None
    ) -> _MessageParts:
        """Retain the wrapper's preferred and fallback body branches until extraction."""
        primary = self._primary(part)
        other_type = (
            ("plain",)
            if primary is not None and primary.get_content_subtype() == "html"
            else ("html",)
        )
        fallback = self._primary(part, other_type) if primary is not None else None
        attachments = set(part.iter_attachments())
        parts = _MessageParts()
        choices: list[tuple[int, _MessageParts]] = []
        named_files: list[tuple[int, _AttachmentRenditions]] = []
        for child in part.iter_parts():
            if primary is not None and self._primary(child) is primary:
                rank, planner, branch_primary, candidate = 0, self, named_primary, primary
            elif fallback is not None and self._primary(child, other_type) is fallback:
                # The fallback can itself contain alternatives. Plan it with the subtype
                # selected by this wrapper, sharing the message's preference-keyed caches.
                rank, planner, candidate = (
                    1,
                    replace(self, _preference=self._preference[::-1]),
                    fallback,
                )
                # When this wrapper supplies the sole named body, both renditions belong
                # to the message. Otherwise a named fallback remains a separate file.
                branch_primary = fallback if named_primary is primary else None
            else:
                if child.is_attachment() or child in attachments:
                    parts.attachments.append((_FileRendition(child),))
                continue
            if planner._is_named_file(child, branch_primary):
                selected = planner._from_named_file(child)
            else:
                selected = planner.from_message(child, named_primary=branch_primary)
            # Signed content has a single designated payload. Its classified anonymous
            # body stays eligible even if get_body() initially picked a named file inside it.
            signed_payload = rank == 0 and part.get_content_type() == "multipart/signed"
            if selected.body and not signed_payload and not selected.includes_body(candidate):
                # A filename can exclude the leaf that led us into this branch. Keep
                # an independent multipart document intact for attachment dispatch.
                if child in attachments:
                    parts.attachments.append((_FileRendition(child),))
                else:
                    parts.attachments.extend(selected.attachments)
                continue
            parts.attachments.extend(selected.attachments)
            if selected.body:
                choices.append((rank, selected))
            if selected.rendition_file is not None:
                named_files.append((rank, selected.rendition_file))

        ranked = [choice for _, choice in sorted(choices, key=lambda item: item[0])]
        if len(ranked) == 1:
            parts.body = ranked[0].body
        elif ranked:
            parts.body = [_BodyAlternatives(ranked)]
        elif named_files:
            parts.rendition_file = min(named_files, key=lambda item: item[0])[1]
        return parts

    def _from_alternative(self, part: MIMEPart, named_primary: MIMEPart | None) -> _MessageParts:
        choices: list[_MessageParts] = []
        named: list[_NamedRendition] = []
        for child in part.iter_parts():
            if child.is_attachment():
                choice = _MessageParts(attachments=[(_FileRendition(child),)])
            elif child.get_filename() and self._primary(child) is not None:
                choice = self._from_named_file(child)
            else:
                choice = self.from_message(child, named_primary=named_primary)
            file = choice.rendition_file
            if file is not None:
                # Promotion and grouping belong to this alternative, not to the cached subtree.
                choice = replace(choice, attachments=choice.attachments.copy())
                primary = self._primary(file[0].part)
                if primary is not None:
                    named.append(_NamedRendition(child, choice, file, primary))
            choices.append(choice)

        rendition_file = None
        if named:
            # A body alternative represents one document. If every rendition is named,
            # it is a file unless this group supplies the whole message's primary body.
            if any(choice.body for choice in choices) or any(
                rendition.primary is named_primary for rendition in named
            ):
                for rendition in named:
                    selected = self.from_body_root(rendition.part)
                    rendition.choice.body = selected.body
                    rendition.choice.attachments = selected.attachments
                    rendition.choice.rendition_file = None
            else:
                ranked_files = sorted(
                    named,
                    key=lambda rendition: self._preference.index(
                        rendition.primary.get_content_subtype()
                    ),
                )
                rendition_file = tuple(
                    file for rendition in ranked_files for file in rendition.file
                )
                first, *remaining = named
                index = first.choice.attachments.index(first.file)
                first.choice.attachments[index] = rendition_file
                for rendition in remaining:
                    rendition.choice.attachments.remove(rendition.file)

        ranked = sorted(
            (choice for choice in choices if choice.body),
            key=lambda choice: min(
                self._preference.index(p.get_content_subtype())
                for p in choice.preferred_body_parts()
            ),
        )
        # Keep independent files from every rendition, even an unselected one.
        return _MessageParts(
            body=[_BodyAlternatives(ranked)] if ranked else [],
            attachments=[file for choice in choices for file in choice.attachments],
            rendition_file=rendition_file,
        )
