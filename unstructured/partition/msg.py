from __future__ import annotations

import io
import os
import re
from functools import cached_property
from typing import IO, Any, Iterator, Optional

from oxmsg import Message
from oxmsg.attachment import Attachment
from oxmsg.domain.constants import PID_RECIPIENT_TYPE

from unstructured.documents.elements import Element, ElementMetadata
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
from unstructured.utils import is_temp_file_path


@partition_runtime_telemetry("msg")
def partition_msg(
    filename: Optional[str] = None,
    *,
    file: Optional[IO[bytes]] = None,
    metadata_filename: Optional[str] = None,
    metadata_last_modified: Optional[str] = None,
    process_attachments: bool = True,
    **kwargs: Any,
) -> list[Element]:
    """Partitions a MSFT Outlook .msg file

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    metadata_filename
        The filename to use for the metadata.
    metadata_last_modified
        The last modified date for the document.
    process_attachments
        If True, partition_email will process email attachments in addition to
        processing the content of the email itself.

    Notes
    -----
    The plain-text body is used when the HTML body is missing or produces no elements. HTML-only
    options, including `skip_headers_and_footers` and `skip_strikethrough`, do not filter the
    plain-text body, so it can include text from a removed header, footer or struck-through passage.
    """
    opts = MsgPartitionerOptions(
        file=file,
        file_path=filename,
        metadata_file_path=metadata_filename,
        metadata_last_modified=metadata_last_modified,
        partition_attachments=process_attachments,
        kwargs=kwargs,
    )

    return list(_MsgPartitioner.iter_message_elements(opts))


def _split_addresses(addresses: str) -> list[str]:
    """Split a comma-separated address-list header value into its addresses.

    A comma inside a quoted display name, like the one in `"Doe, John" <john@example.com>`, or
    inside a parenthesized comment, like the one in `john@example.com (Doe, John)`, is part of that
    address and does not separate two addresses. A backslash escapes the next character inside a
    quoted name or a comment, so `\\"` does not end the name and `\\)` does not end the comment.
    A quote inside a comment is plain text and a parenthesis inside a quoted name is plain text.
    Comments can nest. An unterminated quote or comment runs to the end of the value and leaves
    the addresses before it unchanged.

    A group (`Team: a@example.com, b@example.com;`) contributes its members and not the group
    name. The colon that opens the group and the semicolon that closes it are not part of those
    members. A colon inside quotes, a comment, angle brackets, or a square-bracketed domain
    literal (`alice@[IPv6:2001:db8::1]`) is not a group. An empty group such as
    `undisclosed-recipients:;` contributes nothing, and so does a blank entry from a doubled or
    trailing comma. A comment with no mailbox, such as the `(team)` after a group's semicolon or
    the only contents of `undisclosed-recipients: (hidden);`, is not an address. A comment that
    follows a mailbox, such as `alice@example.com (desk)`, stays with that mailbox. A square
    bracket opens a domain literal only when the literal closes before a comma, quote, comment,
    or angle bracket. Otherwise `[` is ordinary text, so an unclosed bracket does not hide the
    next address. A colon opens a group only when a semicolon follows it with no other group
    colon in between. An unquoted colon in a display name, such as `Support: EMEA`, stays part
    of that name. A semicolon inside angle brackets does not close a group. Parser state stays
    constant apart from the addresses being collected. This is a linear scan.
    """
    parts: list[str] = []
    start = 0
    in_quotes = False
    in_angles = False
    in_group = False
    comment_depth = 0
    escaped = False
    pending_colon: int | None = None
    held_commas: list[int] = []

    def take(end: int) -> None:
        nonlocal start
        part = _trim_entry(addresses[start:end])
        if part and not _is_comment_only(part):
            parts.append(part)
        start = end + 1

    def flush_held_commas() -> None:
        nonlocal held_commas
        for comma in held_commas:
            take(comma)
        held_commas = []

    i = 0
    length = len(addresses)
    while i < length:
        ch = addresses[i]
        if escaped:
            escaped = False
        elif ch == "\\" and (in_quotes or comment_depth):
            escaped = True
        elif in_quotes:
            in_quotes = ch != '"'
        elif ch == "(":
            comment_depth += 1
        elif ch == ")" and comment_depth:
            comment_depth -= 1
        elif comment_depth:
            pass
        elif ch == '"':
            in_quotes = True
        elif ch == "<":
            in_angles = True
        elif ch == ">" and in_angles:
            in_angles = False
        elif in_angles:
            pass
        elif ch == "[":
            literal = _DOMAIN_LITERAL.match(addresses, i)
            if literal:
                i = literal.end() - 1
        elif ch == ":":
            if pending_colon is not None and not in_group:
                # -- the earlier colon was not a group, so commas after it still separate --
                flush_held_commas()
            if not in_group:
                pending_colon = i
        elif ch == ";" and pending_colon is not None and not in_group:
            # -- the pending colon opened a group; its display name is not an address --
            start = pending_colon + 1
            flush_held_commas()
            take(i)
            pending_colon = None
        elif ch == "," and pending_colon is not None and not in_group:
            held_commas.append(i)
        elif ch == ",":
            take(i)
        i += 1
    if pending_colon is not None and not in_group:
        flush_held_commas()
    tail = _trim_entry(addresses[start:])
    if tail and not _is_comment_only(tail):
        parts.append(tail)
    return parts


_DOMAIN_LITERAL = re.compile(r"\[[^][\\,\"()<>]*\]")


def _trim_entry(part: str) -> str:
    """Strip an address, and a trailing separator comma only when quotes and comments are closed."""
    part = part.strip()
    if part.endswith(",") and _quotes_and_comments_closed(part):
        return part[:-1].strip()
    return part


def _quotes_and_comments_closed(part: str) -> bool:
    """True when every quote and comment in `part` is closed."""
    in_quotes = False
    comment_depth = 0
    escaped = False
    for ch in part:
        if escaped:
            escaped = False
        elif ch == "\\" and (in_quotes or comment_depth):
            escaped = True
        elif in_quotes:
            in_quotes = ch != '"'
        elif ch == "(":
            comment_depth += 1
        elif ch == ")" and comment_depth:
            comment_depth -= 1
        elif not comment_depth and ch == '"':
            in_quotes = True
    return not in_quotes and comment_depth == 0


def _sender_entries(sender: str) -> list[str] | None:
    """Sender metadata, keeping a plain representing name as one value.

    `msg.sender` can be a display name rather than an address list. A name such as
    `(Automated Service)` or `Support: EMEA; APAC` is not split and is not dropped as a comment.
    """
    if "@" not in sender and "<" not in sender:
        name = sender.strip()
        return [name] if name else None
    return _split_addresses(sender) or None


def _is_comment_only(part: str) -> bool:
    """True when `part` has no mailbox text outside a parenthesized comment.

    `"(team)"` is only a comment. `alice@example.com (desk)` is a mailbox with a comment attached,
    so it is kept whole by the caller. A quoted display name is mailbox text.
    """
    comment_depth = 0
    escaped = False
    for ch in part:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and comment_depth:
            escaped = True
            continue
        if comment_depth:
            if ch == "(":
                comment_depth += 1
            elif ch == ")":
                comment_depth -= 1
            continue
        if ch == "(":
            comment_depth += 1
            continue
        if ch.isspace() or ch == ",":
            continue
        return False
    # -- an unclosed comment is kept as text rather than dropped as comment-only --
    return comment_depth == 0


class MsgPartitionerOptions:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    def __init__(
        self,
        *,
        file: IO[bytes] | None,
        file_path: str | None,
        metadata_file_path: str | None,
        metadata_last_modified: str | None,
        partition_attachments: bool,
        kwargs: dict[str, Any],
    ):
        self._file = file
        self._file_path = file_path
        self._metadata_file_path = metadata_file_path
        self._metadata_last_modified = metadata_last_modified
        self._partition_attachments = partition_attachments
        self._kwargs = kwargs

    @cached_property
    def extra_msg_metadata(self) -> ElementMetadata:
        """ElementMetadata suitable for use on an element formed from message content.

        These are only the metadata fields specific to email messages. The remaining metadata
        fields produced by the delegate partitioner are used as produced.

        None of these metadata fields change based on the element, so we just compute it once.
        """
        msg = self.msg
        # -- header names are case-insensitive; Outlook writes `CC:`, `BCC:` and `Message-ID:` --
        headers = {name.lower(): value for name, value in msg.message_headers.items()}

        # -- MSG recipient tables contain all three roles, not just To recipients. The low
        # -- two bits hold the role, independently of flags such as MAPI_SUBMITTED. Preserve
        # -- the previous To fallback for incomplete records missing the role property. --
        recipient_addresses: dict[int, list[str]] = {1: [], 2: [], 3: []}
        for recipient in msg.recipients:
            recipient_type = recipient.properties.int_prop_value(PID_RECIPIENT_TYPE)
            role = recipient_type & 3 if recipient_type is not None else 1
            if role in recipient_addresses and (address := recipient.email_address):
                recipient_addresses[role].append(address)

        sent_from = _sender_entries(sender) if (sender := msg.sender) else None
        sent_to = recipient_addresses[1] or None
        bcc_recipient = (
            (_split_addresses(bcc) or None)
            if (bcc := headers.get("bcc"))
            else recipient_addresses[3] or None
        )
        cc_recipient = (
            (_split_addresses(cc) or None)
            if (cc := headers.get("cc"))
            else recipient_addresses[2] or None
        )
        if email_message_id := headers.get("message-id"):
            email_message_id = re.sub(r"^<|>$", "", email_message_id)  # Strip angle brackets

        element_metadata = ElementMetadata(
            bcc_recipient=bcc_recipient,
            cc_recipient=cc_recipient,
            email_message_id=email_message_id,
            sent_from=sent_from,
            sent_to=sent_to,
            subject=msg.subject or None,
        )
        element_metadata.detection_origin = "msg"

        return element_metadata

    @cached_property
    def is_encrypted(self) -> bool:
        """True when message is encrypted."""
        # NOTE(robinson) - Per RFC 2015, the content type for emails with PGP encrypted content
        # is multipart/encrypted (ref: https://www.ietf.org/rfc/rfc2015.txt)
        # NOTE(scanny) - pretty sure we're going to want to dig deeper to discover messages that are
        # encrypted with something other than PGP.
        #   - might be able to distinguish based on PID_MESSAGE_CLASS = 'IPM.Note.Signed'
        #   - Content-Type header might include "application/pkcs7-mime" for Microsoft S/MIME
        #     encryption.
        return "encrypted" in self.msg.message_headers.get("Content-Type", "")

    @cached_property
    def metadata_file_path(self) -> str | None:
        """Best available path for MSG file.

        The value is the caller supplied `metadata_filename` if present, falling back to the
        source file-path if that was provided, otherwise `None`.
        """
        return self._metadata_file_path or self._file_path

    @cached_property
    def metadata_last_modified(self) -> str | None:
        """Caller override for `.metadata.last_modified` to be applied to all elements."""
        email_date = sent_date.isoformat() if (sent_date := self.msg.sent_date) else None
        return self._metadata_last_modified or email_date or self._last_modified

    @cached_property
    def msg(self) -> Message:
        """The `oxmsg.Message` object loaded from file or filename."""
        return Message.load(self._msg_file)

    @cached_property
    def partition_attachments(self) -> bool:
        """True when message attachments should also be partitioned."""
        return self._partition_attachments

    @cached_property
    def partitioning_kwargs(self) -> dict[str, Any]:
        """The "extra" keyword arguments received by `partition_msg()`.

        These are passed along to delegate partitioners which extract keyword args like
        `chunking_strategy` etc. in their decorators to control metadata behaviors, etc.
        """
        return self._kwargs

    @cached_property
    def _last_modified(self) -> str | None:
        """The best last-modified date available from source-file, None if not available."""
        if not self._file_path or is_temp_file_path(self._file_path):
            return None

        return get_last_modified_date(self._file_path)

    @cached_property
    def _msg_file(self) -> str | IO[bytes]:
        """The source for the bytes of the message, either a file-path or a file-like object."""
        if file_path := self._file_path:
            return file_path

        if file := self._file:
            return file

        raise ValueError("one of `file` or `filename` arguments must be provided")


class _MsgPartitioner:
    """Partitions Outlook email message (MSG) files."""

    def __init__(self, opts: MsgPartitionerOptions):
        self._opts = opts

    @classmethod
    def iter_message_elements(cls, opts: MsgPartitionerOptions) -> Iterator[Element]:
        """Partition MS Outlook email messages (.msg files) into elements."""
        if opts.is_encrypted:
            logger.warning("Encrypted email detected. Partitioner will return an empty list.")
            return

        yield from cls(opts)._iter_message_elements()

    def _iter_message_elements(self) -> Iterator[Element]:
        """Partition MS Outlook email messages (.msg files) into elements."""
        yield from self._iter_message_body_elements()

        if not self._opts.partition_attachments:
            return

        for attachment in self._attachments:
            yield from _AttachmentPartitioner.iter_elements(attachment, self._opts)

    @cached_property
    def _attachments(self) -> tuple[Attachment, ...]:
        """The `oxmsg.attachment.Attachment` objects for this message."""
        return tuple(self._opts.msg.attachments)

    def _iter_message_body_elements(self) -> Iterator[Element]:
        """Partition the message body (but not the attachments)."""
        msg = self._opts.msg
        elements: list[Element] = []

        html_body = msg.html_body
        if html_body:
            elements = partition_html(
                text=html_body,
                metadata_filename=self._opts.metadata_file_path,
                metadata_file_type=FileType.MSG,
                metadata_last_modified=self._opts.metadata_last_modified,
                **self._opts.partitioning_kwargs,
            )

        # -- an HTML body that produces no elements must not hide the plain-text body --
        if not elements:
            try:
                text_body = msg.body
            except (UnicodeDecodeError, LookupError):
                # -- an unreadable fallback must not lose the attachments of a message that has an
                # -- HTML body, but it is an error when it's the only body the message has --
                if not html_body:
                    raise
                logger.warning("Could not decode the plain-text body; skipping it.")
                text_body = None
            if text_body:
                elements = partition_text(
                    text=text_body,
                    metadata_filename=self._opts.metadata_file_path,
                    metadata_file_type=FileType.MSG,
                    metadata_last_modified=self._opts.metadata_last_modified,
                    **self._opts.partitioning_kwargs,
                )

        # -- augment the element metadata with email-specific values --
        email_specific_metadata = self._opts.extra_msg_metadata
        for e in elements:
            e.metadata.update(email_specific_metadata)
            yield e


class _AttachmentPartitioner:
    """Partitions an attachment to a MSG file."""

    def __init__(self, attachment: Attachment, opts: MsgPartitionerOptions):
        self._attachment = attachment
        self._opts = opts

    @classmethod
    def iter_elements(
        cls, attachment: Attachment, opts: MsgPartitionerOptions
    ) -> Iterator[Element]:
        """Partition an `oxmsg.attachment.Attachment` from an Outlook email message (.msg file)."""
        return cls(attachment, opts)._iter_elements()

    def _iter_elements(self) -> Iterator[Element]:
        """Partition the file in an `oxmsg.attachment.Attachment` into elements."""
        from unstructured.partition.auto import partition

        with io.BytesIO(self._file_bytes) as file:
            # -- partition the attachment --
            try:
                elements = partition(
                    file=file,
                    metadata_filename=self._attachment_file_name,
                    metadata_last_modified=self._attachment_last_modified,
                    **self._opts.partitioning_kwargs,
                )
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
                    e.metadata.attached_to_filename = self._opts.metadata_file_path
                    mark_as_attachment_element(e, attachment_id)
                # -- the sender controls an attachment's content, e.g. an element JSON file, so it
                # -- must not set where the message came from or who may read it. This covers the
                # -- element's own metadata only, not the elements inside `orig_elements` --
                e.metadata.url = None
                e.metadata.data_source = self._opts.partitioning_kwargs.get("data_source_metadata")
                yield e

    @cached_property
    def _attachment_file_name(self) -> str:
        """The original name of the attached file, no path.

        This value is 'unknown' if it is not present in the MSG file (not expected).
        The filename is sanitized to prevent path traversal attacks.
        """
        raw_filename = self._attachment.file_name or "unknown"

        # Sanitize the filename to prevent path traversal attacks
        # Remove any path components for both Unix and Windows paths
        # Use both separators to handle cross-platform attacks
        safe_filename = os.path.basename(raw_filename.replace("\\", "/"))

        # Remove null bytes and other control characters
        safe_filename = safe_filename.replace("\0", "")

        # If the filename becomes empty after sanitization, use a default
        if not safe_filename or safe_filename in (".", ".."):
            safe_filename = "unknown"

        return safe_filename

    @cached_property
    def _attachment_last_modified(self) -> str | None:
        """ISO8601 string timestamp of attachment last-modified date.

        This value generally available on the attachment and will be the most reliable last-modifed
        time. There are fallbacks for when it is not present, ultimately `None` if we have no way
        of telling.
        """
        if last_modified := self._attachment.last_modified:
            return last_modified.isoformat()
        return self._opts.metadata_last_modified

    @cached_property
    def _file_bytes(self) -> bytes:
        """The bytes of the attached file."""
        return self._attachment.file_bytes or b""
