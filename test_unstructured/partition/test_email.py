# pyright: reportPrivateUsage=false

"""Test suite for `unstructured.partition.email` module."""

from __future__ import annotations

import base64
import email.policy
import io
import os
import tempfile
from email.message import EmailMessage
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import IO, Any

import pytest

from test_unstructured.unit_utils import (
    FixtureRequest,
    LogCaptureFixture,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.cleaners.core import group_broken_paragraphs
from unstructured.documents.elements import (
    CompositeElement,
    Element,
    ListItem,
    NarrativeText,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.auto import _PartitionerLoader, partition
from unstructured.partition.email import (
    EmailPartitioningContext,
    _MessagePlanner,  # pyright: ignore[reportPrivateUsage]
    _unwrap_flowed_text,  # pyright: ignore[reportPrivateUsage]
    partition_email,
)

EXPECTED_OUTPUT = [
    NarrativeText(text="This is a test email to use for unit tests."),
    Text(text="Important points:"),
    ListItem(text="Roses are red"),
    ListItem(text="Violets are blue"),
]


def test_partition_email_from_filename_can_partition_an_RFC_822_email():
    assert partition_email(example_doc_path("eml/simple-rfc-822.eml")) == [
        NarrativeText("This is an RFC 822 email message."),
        NarrativeText(
            "An RFC 822 message is characterized by its simple, text-based format, which includes"
            ' a header and a body. The header contains structured fields such as "From", "To",'
            ' "Date", and "Subject", each followed by a colon and the corresponding information.'
            " The body follows the header, separated by a blank line, and contains the main"
            " content of the email."
        ),
        NarrativeText(
            "The structure ensures compatibility and readability across different email systems"
            " and clients, adhering to the standards set by the Internet Engineering Task Force"
            " (IETF)."
        ),
    ]


def test_partition_email_from_file_can_partition_an_email():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        assert partition_email(file=f) == EXPECTED_OUTPUT


def test_partition_email_from_spooled_temp_file_can_partition_an_email():
    with tempfile.SpooledTemporaryFile() as file:
        with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
            file.write(f.read())
        file.seek(0)

        assert partition_email(file=file) == EXPECTED_OUTPUT


@pytest.mark.parametrize("buffering", [0, -1])
def test_partition_email_reads_a_file_like_object_that_cannot_seek(buffering):
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    reader_fd, writer_fd = os.pipe()
    with os.fdopen(writer_fd, "wb") as writer:
        writer.write(eml_bytes)
    with os.fdopen(reader_fd, "rb", buffering=buffering) as reader:
        assert not reader.seekable()
        elements = partition_email(file=reader)
        assert reader.read() == b""
        assert not reader.closed

    assert elements == expected


@pytest.mark.parametrize("buffering", [0, -1])
def test_partition_email_does_not_parse_a_nonblocking_pipe_prefix(buffering):
    reader_fd, writer_fd = os.pipe()
    with (
        os.fdopen(reader_fd, "rb", buffering=buffering) as reader,
        os.fdopen(writer_fd, "wb") as writer,
    ):
        os.set_blocking(reader_fd, False)
        writer.write(b"Subject: test\nContent-Type: text/plain\n\nPartial body.")
        writer.flush()
        with pytest.raises(ValueError, match="would block"):
            partition_email(file=reader)
        assert not reader.closed


def test_partition_email_rewinds_io_base_with_inherited_seekable():
    class RewindableAdapter(io.IOBase):
        def __init__(self, data):
            self.stream = io.BytesIO(data)

        def read(self, size=-1):
            return self.stream.read(size)

        def seek(self, offset, whence=0):
            return self.stream.seek(offset, whence)

    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()
    expected = partition_email(file=io.BytesIO(eml_bytes))
    stream = RewindableAdapter(eml_bytes)
    assert not stream.seekable()
    stream.read(350)
    assert partition_email(file=stream) == expected


def test_partition_email_propagates_unrelated_seek_error():
    class BrokenSeek(io.BytesIO):
        def seek(self, offset, whence=0):
            raise OSError("seek failed")

    with pytest.raises(OSError, match="seek failed"):
        partition_email(file=BrokenSeek(b"Subject: test\n\nMessage"))


def test_partition_email_still_rewinds_a_seekable_file():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    stream = io.BytesIO(eml_bytes)
    stream.read(7)  # -- like a caller that peeked at the first bytes before partitioning --
    elements = partition_email(file=stream)

    assert elements == expected


class _StreamWithoutSeekableQuery:
    """Readable, rewindable adapter without the optional seekable() query."""

    def __init__(self, stream):
        self.stream = stream

    def read(self, *args):
        return self.stream.read(*args)

    def seek(self, *args):
        return self.stream.seek(*args)


def test_partition_email_still_rewinds_a_stream_without_a_seekable_query():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    stream = io.BytesIO(eml_bytes)
    stream.read(7)
    elements = partition_email(file=_StreamWithoutSeekableQuery(stream))

    assert elements == expected
    assert stream.tell() == len(eml_bytes)


def test_partition_email_can_partition_an_HTML_only_email_with_Base64_ISO_8859_1_charset():
    assert partition_email(example_doc_path("eml/mime-html-only.eml")) == [
        NarrativeText("This is a text/html part."),
        NarrativeText(
            "The first emoticon, :) , was proposed by Scott Fahlman in 1982 to indicate just or"
            " sarcasm in text emails."
        ),
        NarrativeText(
            "Gmail was launched by Google in 2004 with 1 GB of free storage, significantly more"
            " than what other services offered at the time."
        ),
    ]


def test_extract_email_from_text_plain_matches_elements_extracted_from_text_html():
    file_path = example_doc_path("eml/fake-email.eml")

    elements_from_text = partition_email(file_path, content_source="text/plain")
    elements_from_html = partition_email(file_path, content_source="text/html")

    assert all(e.text == eo.text for e, eo in zip(elements_from_text, EXPECTED_OUTPUT))
    assert elements_from_html == EXPECTED_OUTPUT
    assert all(eh.text == et.text for eh, et in zip(elements_from_html, elements_from_text))


def test_partition_email_round_trips_via_json():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert_round_trips_through_JSON(elements)


# -- transfer-encodings --------------------------------------------------------------------------


def test_partition_email_partitions_an_HTML_part_with_Base64_encoded_UTF_8_charset():
    assert partition_email(example_doc_path("eml/fake-email-b64.eml")) == EXPECTED_OUTPUT


def test_partition_email_partitions_a_text_plain_part_with_Base64_encoded_windows_1255_charset():
    elements = partition_email(
        example_doc_path("eml/email-no-utf8-2008-07-16.062410.eml"),
        content_source="text/plain",
    )

    assert len(elements) == 30
    assert elements[1].text.startswith("אני חושב שזה לא יהיה מקצועי והוגן שאני אראה לך היכן")


@pytest.mark.parametrize("charset", ["ks_c_5601-1987", "euc-kr"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_partition_email_reads_cp949_hangul_in_a_part_labelled_as_euc_kr(
    charset: str, subtype: str
):
    # -- "똠" and "뷁" are in code page 949 but not in KS X 1001, the strict EUC-KR set --
    text = "똠방각하 뷁 회의 안내"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode("cp949"), maintype="text", subtype=subtype, cte="base64")
    msg.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert elements[0].text == text


def test_partition_email_keeps_reading_valid_euc_kr_as_euc_kr():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("회의 안내".encode("euc_kr"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "euc-kr")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "회의 안내"


def test_partition_email_composes_a_euc_kr_makeup_sequence():
    # -- Python's EUC-KR codec writes "똠" as a KS X 1001 makeup sequence; code page 949 would
    # -- read those bytes as separate jamo, so strict EUC-KR must come first --
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("똠 회의".encode("euc_kr"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "euc-kr")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "똠 회의"


def test_partition_email_replaces_only_the_undecodable_bytes_of_a_damaged_euc_kr_part():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    payload = "똠방각하 ".encode("cp949") + b"\xff" + " 회의 안내".encode("cp949")
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "ks_c_5601-1987")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "똠방각하 \ufffd 회의 안내"


def test_partition_email_reads_cp949_hangul_in_a_text_attachment_labelled_as_euc_kr():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "똠방각하 뷁 회의 안내".encode("cp949"),
        maintype="text",
        subtype="plain",
        filename="notes.txt",
    )
    attachment = next(msg.iter_attachments())
    attachment.set_param("charset", "ks_c_5601-1987")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["똠방각하 뷁 회의 안내"]


@pytest.mark.parametrize("charset", [None, "us-ascii"])
def test_partition_email_reads_a_UTF_8_attachment_that_does_not_declare_its_charset(
    charset: str | None,
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "Réunion à Orléans avec Zoë".encode(),
        maintype="text",
        subtype="plain",
        filename="notes.txt",
    )
    if charset:
        next(msg.iter_attachments()).set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["Réunion à Orléans avec Zoë"]


@pytest.mark.parametrize("cte", ["base64", "8bit"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_partition_email_reads_a_UTF_8_body_that_does_not_declare_its_charset(
    subtype: str, cte: str
):
    text = "Réunion à Orléans avec Zoë"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode(), maintype="text", subtype=subtype, cte=cte)

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == text


def test_partition_email_does_not_guess_the_encoding_of_undeclared_text_that_is_not_UTF_8():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("Café at noon".encode("cp1252"), maintype="text", subtype="plain", cte="base64")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "Caf\ufffd at noon"


def test_partition_email_partitions_an_html_part_with_quoted_printable_encoded_ISO_8859_1_charset():
    elements = partition_email(
        example_doc_path("eml/email-no-utf8-2014-03-17.111517.eml"),
        content_source="text/html",
        process_attachments=False,
    )

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    # "Google Accounts" is the alt text of the logo in the first table cell
    assert elements[0].text.startswith(
        "Google Accounts Slava Gxyzxyz Hi Slava, The password for your Google"
    )


# -- edge-cases ----------------------------------------------------------------------------------


def test_partition_email_does_not_split_hyphenated_values_in_the_body():
    """`.eml` bodies are dense with short `Field: value` lines, the worst case for the bug.

    Each of these lines used to become one element per hyphen-delimited fragment, so a regex
    or PII pass downstream could never match the value.
    """
    assert [e.text for e in partition_email(example_doc_path("eml/hyphenated-values.eml"))] == [
        "Customer: Acme Corp",
        "Phone: 555-123-4567",
        "SSN: 456-78-9012",
        "Effective: 2026-08-19",
        "Card: 4111-1111-1111-1111",
        "Contact: Jean-Luc Picard",
        "Service: my-service-prod",
        "Thanks",
    ]


def test_partition_email_accepts_a_whitespace_only_file():
    """Should produce no elements but should not raise an exception."""
    assert partition_email(example_doc_path("eml/empty.eml")) == []


def test_partition_email_can_partition_an_empty_email():
    assert (
        partition_email(example_doc_path("eml/mime-no-body.eml"), process_attachments=False) == []
    )


def test_partition_email_falls_back_to_plain_text_when_the_html_part_is_only_a_comment():
    msg = EmailMessage()
    msg["Subject"] = "Hi"
    msg["From"] = "a@example.com"
    msg["To"] = "b@example.com"
    msg.set_content("Hello there, the plain-text body is fine.")
    msg.add_alternative("<!-- tracking pixel removed -->", subtype="html")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert [e.text for e in elements] == ["Hello there, the plain-text body is fine."]


def test_partition_email_does_not_break_on_an_encrypted_message():
    assert (
        partition_email(example_doc_path("eml/fake-encrypted.eml"), process_attachments=False) == []
    )


def test_partition_email_finds_content_when_it_is_marked_with_content_disposition_inline():
    elements = partition_email(
        example_doc_path("eml/email-inline-content-disposition.eml"), process_attachments=False
    )

    assert len(elements) == 1
    e = elements[0]
    assert isinstance(e, Text)
    assert e.text == "This is a test of inline"


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
def test_partition_email_reads_an_html_body_split_by_an_inline_attachment(content_source: str):
    """Apple Mail sends a file placed inside the text as a `multipart/mixed` alternative: an HTML
    part, the file, and another HTML part."""
    elements = partition_email(
        example_doc_path("eml/mime-html-split-by-inline-attachment.eml"),
        content_source=content_source,
    )
    if content_source == "text/html":
        assert [e.text for e in elements[:-1]] == [
            "Here is the report.",
            "Let me know what you think.",
        ]
    else:
        assert (
            " ".join(e.text for e in elements[:-1])
            == "Here is the report. <report.txt> Let me know what you think."
        )
    assert elements[-1].text == "Quarterly report."
    assert elements[-1].metadata.filename == "report.txt"
    assert elements[-1].metadata.attached_to_filename == "mime-html-split-by-inline-attachment.eml"


def _html(text: str) -> MIMEText:
    return MIMEText(f"<html><body><p>{text}</p></body></html>", "html")


def _inline_file() -> MIMEText:
    part = MIMEText("a,b\n1,2\n", "csv")
    part.add_header("Content-Disposition", "inline", filename="table.csv")
    return part


def _mixed(*parts: MIMEText | MIMEMultipart) -> MIMEMultipart:
    mixed = MIMEMultipart("mixed")
    mixed["Subject"] = "A body in several parts"
    for part in parts:
        mixed.attach(part)
    return mixed


def _alternative_body(text: str) -> MIMEMultipart:
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(text, "plain"))
    alternative.attach(_html(text))
    return alternative


def _related_body(text: str, image_filename: str | None = None) -> MIMEMultipart:
    related = MIMEMultipart("related")
    related.attach(_html(text))
    image = MIMEImage(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", "gif")
    image.add_header("Content-ID", "<logo>")
    if image_filename:
        image.add_header("Content-Disposition", "inline", filename=image_filename)
    related.attach(image)
    return related


@pytest.mark.parametrize(
    ("message", "expected_texts"),
    [
        (
            _mixed(_html("Text before the file."), _inline_file(), _html("Text after the file.")),
            ["Text before the file.", "Text after the file."],
        ),
        (
            _mixed(
                _related_body("Text before the file."),
                _inline_file(),
                _html("Text after the file."),
            ),
            ["Text before the file.", "Text after the file."],
        ),
        (
            _mixed(_alternative_body("The message."), MIMEText("The list footer.", "plain")),
            ["The message.", "The list footer."],
        ),
    ],
    ids=["html-parts", "related-then-html", "footer-part"],
)
def test_partition_email_reads_every_inline_part_of_a_mixed_body(
    message: MIMEMultipart, expected_texts: list[str]
):
    elements = partition_email(file=io.BytesIO(message.as_bytes()), process_attachments=False)

    assert [e.text for e in elements] == expected_texts


@pytest.mark.parametrize(
    ("message", "expected_texts", "expected_attachments"),
    [
        (
            _mixed(_html("Text before the file."), _inline_file(), _html("Text after the file.")),
            ["Text before the file.", "Text after the file."],
            ["table.csv"],
        ),
        (
            _mixed(_alternative_body("The message."), _alternative_body("The list footer.")),
            ["The message.", "The list footer."],
            [],
        ),
    ],
    ids=["html-parts", "alternative-parts"],
)
def test_partition_email_does_not_partition_a_body_part_again_as_an_attachment(
    request: FixtureRequest,
    message: MIMEMultipart,
    expected_texts: list[str],
    expected_attachments: list[str],
):
    """`iter_attachments()` hands over the second body-like part of a kind as an attachment."""
    partition_ = function_mock(request, "unstructured.partition.auto.partition", return_value=[])

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert [e.text for e in elements] == expected_texts
    assert [c.kwargs["metadata_filename"] for c in partition_.call_args_list] == (
        expected_attachments
    )


@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("forward_name", [None, "forwarded.eml"])
def test_partition_email_preserves_nested_mime_ownership(
    process_attachments: bool, forward_name: str | None
):
    outer = EmailMessage()
    outer["Subject"] = "Outer"
    outer.make_mixed()
    inner = EmailMessage()
    inner.set_content("The first body fragment.", subtype="html")
    inner.add_attachment("Read the report.", filename="report.txt")
    outer.attach(inner)
    related = EmailMessage()
    related.set_content("<p>The second body fragment.</p>", subtype="html")
    related.add_related("Read the appendix.", filename="appendix.txt")
    outer.attach(related)
    forwarded = EmailMessage()
    forwarded["Subject"] = "Forwarded"
    forwarded.set_content("The forwarded message.")
    forwarded.add_attachment("Read the enclosure.", filename="enclosure.txt")
    outer.add_attachment(forwarded, filename=forward_name)

    elements = partition_email(
        file=io.BytesIO(outer.as_bytes()),
        metadata_filename="outer.eml",
        process_attachments=process_attachments,
    )

    expected = [
        ("The first body fragment.", "outer.eml", None, "Outer", "message/rfc822"),
        ("The second body fragment.", "outer.eml", None, "Outer", "message/rfc822"),
    ]
    if process_attachments:
        expected += [
            ("Read the report.", "report.txt", "outer.eml", None, "text/plain"),
            ("Read the appendix.", "appendix.txt", "outer.eml", None, "text/plain"),
            ("The forwarded message.", forward_name, "outer.eml", "Forwarded", "message/rfc822"),
            ("Read the enclosure.", "enclosure.txt", forward_name, None, "text/plain"),
        ]
    assert [
        (
            e.text,
            e.metadata.filename,
            e.metadata.attached_to_filename,
            e.metadata.subject,
            e.metadata.filetype,
        )
        for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("html_first", [False, True])
def test_partition_email_reads_two_versions_of_a_mixed_body_once(
    content_source: str, html_first: bool
):
    versions = [
        MIMEText("Status\n\nAll systems\nare up."),
        _html("Status</p><p>All <b>systems</b> are up."),
    ]
    message = _mixed(*(reversed(versions) if html_first else versions), MIMEText("The footer."))

    elements = partition_email(file=io.BytesIO(message.as_bytes()), content_source=content_source)

    assert " ".join(e.text for e in elements) == "Status All systems are up. The footer."
    # -- only the HTML version has emphasis --
    has_emphasis = any(e.metadata.emphasized_text_contents for e in elements)
    assert has_emphasis is (content_source == "text/html")


def test_partition_email_keeps_neighboring_plain_and_html_parts_whose_text_differs():
    message = _mixed(MIMEText("The message."), _html("The message. And one more thing."))

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert " ".join(e.text for e in elements) == "The message. The message. And one more thing."


def _split_by_a_file(later_part: bytes) -> bytes:
    """A message with an HTML part, an inline CSV file, and then `later_part`."""
    return b"\n".join(
        [
            b"From: sender@example.org",
            b"MIME-Version: 1.0",
            b'Content-Type: multipart/mixed; boundary="b"',
            b"",
            b"--b",
            b"Content-Type: text/html; charset=utf-8",
            b"",
            b"<p>Here is the report.</p>",
            b"--b",
            b"Content-Type: text/csv",
            b'Content-Disposition: inline; filename="report.csv"',
            b"",
            b"a,b",
            b"--b",
            later_part,
            b"--b--",
            b"",
        ]
    )


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        (b"", "Let me know what you think before the end of the week."),
        (b"; delsp=yes", "Let me know what you thinkbefore the end of the week."),
    ],
)
def test_partition_email_joins_the_flowed_lines_of_a_later_body_part(
    parameters: bytes, expected: str
):
    message = _split_by_a_file(
        b"Content-Type: text/plain; charset=utf-8; format=flowed" + parameters + b"\n\n"
        b"Let me know what you think \nbefore the end of the week.\nThanks for reading it."
    )

    elements = partition_email(file=io.BytesIO(message), process_attachments=False)

    assert [e.text for e in elements] == [
        "Here is the report.",
        expected,
        "Thanks for reading it.",
    ]


@pytest.mark.parametrize("subtype", [b"plain", b"html"])
def test_partition_email_reads_undeclared_utf_8_in_a_later_body_part(subtype: bytes):
    text = "Le café est fermé à Noël."
    message = _split_by_a_file(
        b"Content-Type: text/" + subtype + b"\nContent-Transfer-Encoding: 8bit\n\n" + text.encode()
    )

    elements = partition_email(file=io.BytesIO(message), process_attachments=False)

    assert [e.text for e in elements] == ["Here is the report.", text]


@pytest.mark.parametrize("process_attachments", [False, True])
def test_partition_email_reads_mixed_content_of_a_signed_message_once(process_attachments: bool):
    signed = MIMEMultipart("signed")
    note = MIMEText("Read the attached note.")
    note.add_header("Content-Disposition", "attachment", filename="signed.txt")
    signed.attach(_mixed(_html("Read the signed body."), note, _html("This is the footer.")))
    # Empty signature produces no text elements.
    signed.attach(MIMEText("", "plain"))

    elements = partition_email(
        file=io.BytesIO(signed.as_bytes()),
        metadata_filename="signed.eml",
        process_attachments=process_attachments,
    )

    expected = [
        ("Read the signed body.", "signed.eml", None),
        ("This is the footer.", "signed.eml", None),
    ]
    if process_attachments:
        expected.append(("Read the attached note.", "signed.txt", "signed.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_signed_inline_file_respects_attachment_flag(subtype, process_attachments, content_source):
    filename = "note.txt" if subtype == "plain" else "note.html"
    note = MIMEText("Signed note.") if subtype == "plain" else _html("Signed note.")
    if subtype == "plain":
        note.add_header("Content-Disposition", "inline", filename=filename)
    else:
        note.set_param("name", filename)
    signed = MIMEMultipart("signed")
    signed.attach(note)
    signed.attach(MIMEApplication(b"", _subtype="pgp-signature"))
    message = _mixed(MIMEText("Outer body.", subtype), signed)

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        languages=["eng"],
    )

    expected = [("Outer body.", "outer.eml", "message/rfc822", None)]
    if process_attachments:
        expected.append(("Signed note.", filename, f"text/{subtype}", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("has_outer_body", [False, True])
def test_named_alternatives_represent_one_document(
    content_source, process_attachments, signed, has_outer_body
):
    plain = MIMEText("Plain note.")
    plain.add_header("Content-Disposition", "inline", filename="note.txt")
    html = _html("HTML note.")
    html.set_param("name", "note.html")
    document = MIMEMultipart("alternative")
    document.attach(plain)
    document.attach(html)
    if signed:
        wrapper = MIMEMultipart("signed")
        wrapper.attach(document)
        wrapper.attach(MIMEApplication(b"", _subtype="pgp-signature"))
        document = wrapper
    message = _mixed(_alternative_body("Outer body."), document) if has_outer_body else document

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        languages=["eng"],
    )
    text, filename = (
        ("Plain note.", "note.txt")
        if content_source == "text/plain"
        else ("HTML note.", "note.html")
    )
    expected = [("Outer body.", "outer.eml", "message/rfc822", None)] if has_outer_body else []
    if not has_outer_body:
        expected.append((text, "outer.eml", "message/rfc822", None))
    elif process_attachments:
        expected.append((text, filename, content_source, "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected


def test_sole_named_alternative_retries_empty_html_and_retains_independent_file():
    message = MIMEMultipart("alternative")
    html = MIMEText("<header>Filtered.</header>", "html")
    html.set_param("name", "body.html")
    plain = MIMEText("Plain fallback.")
    plain.set_param("name", "body.txt")
    note = MIMEText("Separate file.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    for part in (html, plain, note):
        message.attach(part)
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    assert [(e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements] == [
        ("Plain fallback.", "outer.eml", None),
        ("Separate file.", "note.txt", "outer.eml"),
    ]


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("related_root", [False, True])
def test_wrapped_named_renditions_keep_rendering_role_and_usable_fallback(
    signed, process_attachments, content_source, related_root
):
    prefer_html = content_source == "text/html"
    plain = MIMEText("Plain fallback." if prefer_html else "")
    plain.add_header("Content-Disposition", "inline", filename="body.txt")
    html = MIMEText(
        "<header>Filtered.</header>" if prefer_html else "<p>HTML fallback.</p>", "html"
    )
    html.set_param("name", "body.html")
    renditions = MIMEMultipart("alternative")
    renditions.attach(plain)
    renditions.attach(html)
    note = MIMEText("Separate file.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    renditions.attach(note)
    document = renditions
    if signed:
        document = MIMEMultipart("signed")
        document.attach(renditions)
        document.attach(MIMEApplication(b"", _subtype="pgp-signature"))
    if related_root:
        document["Content-ID"] = "<root>"
        related = MIMEMultipart("related", start="<root>")
        image = MIMEImage(b"GIF89a", "gif")
        image["Content-ID"] = "<resource>"
        related.attach(image)
        related.attach(document)
        document = related
    message = _mixed(document, _html("Continuation."))
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    fallback = "Plain fallback." if prefer_html else "HTML fallback."
    expected = []
    if related_root:
        expected.append((fallback, "outer.eml", "message/rfc822", None))
    expected.append(("Continuation.", "outer.eml", "message/rfc822", None))
    if process_attachments:
        if not related_root:
            expected.append(
                (
                    fallback,
                    "body.txt" if prefer_html else "body.html",
                    "text/plain" if prefer_html else "text/html",
                    "outer.eml",
                )
            )
        expected.append(("Separate file.", "note.txt", "text/plain", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("has_outer_body", [False, True])
def test_named_rendition_in_mixed_group_retains_its_separate_file(content_source, has_outer_body):
    plain = MIMEText("Plain note.")
    plain.set_param("name", "doc.txt")
    html = _html("HTML note.")
    html.set_param("name", "doc.html")
    note = MIMEText("Independent file.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    document = MIMEMultipart("alternative")
    document.attach(plain)
    document.attach(_mixed(html, note))
    message = _mixed(_html("Outer body."), document) if has_outer_body else document
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        languages=["eng"],
    )
    text, filename = (
        ("Plain note.", "doc.txt") if content_source == "text/plain" else ("HTML note.", "doc.html")
    )
    expected = [("Outer body.", "outer.eml", None)] if has_outer_body else []
    expected.append(
        (text, filename if has_outer_body else "outer.eml", "outer.eml" if has_outer_body else None)
    )
    expected.append(("Independent file.", "note.txt", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("process_attachments", [True, False])
@pytest.mark.parametrize("html_text", ["<p>HTML document.</p>", "", "<header>Filtered.</header>"])
def test_named_multipart_rendition_keeps_its_enclosure_when_selecting_document(
    content_source, process_attachments, html_text
):
    plain = MIMEText("Plain document.")
    plain.add_header("Content-Disposition", "inline", filename="doc.txt")
    note = MIMEText("Independent enclosure.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    compound = _mixed(MIMEText(html_text, "html"), note)
    compound.add_header("Content-Disposition", "inline", filename="doc.eml")
    renditions = MIMEMultipart("alternative")
    renditions.attach(plain)
    renditions.attach(compound)
    message = _mixed(_alternative_body("Outer body."), renditions)
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    expected = [("Outer body.", "outer.eml", "message/rfc822", None)]
    if process_attachments:
        if content_source == "text/html" and html_text.startswith("<p>"):
            expected.append(("HTML document.", "doc.eml", "message/rfc822", "outer.eml"))
        else:
            expected.append(("Plain document.", "doc.txt", "text/plain", "outer.eml"))
        expected.append(("Independent enclosure.", "note.txt", "text/plain", "doc.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [True, False])
def test_promoted_multipart_body_has_one_role(content_source, process_attachments, monkeypatch):
    note = MIMEText("Separate note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    rich = _mixed(_html("Rich body."), note)
    rich.add_header("Content-Disposition", "inline", filename="rich.eml")
    message = MIMEMultipart("alternative")
    message.attach(MIMEText("Plain body."))
    message.attach(rich)
    data = message.as_bytes()
    ctx = EmailPartitioningContext(
        file=io.BytesIO(data),
        content_source=content_source,
        process_attachments=process_attachments,
    )

    seen = set()
    classify = _MessagePlanner._classify

    def classify_once(planner, part, is_message_root, named_primary):
        key = (part, is_message_root, named_primary)
        assert key not in seen
        seen.add(key)
        return classify(planner, part, is_message_root, named_primary)

    with monkeypatch.context() as patch:
        patch.setattr(_MessagePlanner, "_classify", classify_once)
        (group,) = ctx.parts.body
    assert seen
    assert all(choice.rendition_file is None for choice in group.choices)
    elements = partition_email(
        file=io.BytesIO(data),
        content_source=content_source,
        process_attachments=process_attachments,
        metadata_filename="outer.eml",
        languages=["eng"],
    )
    expected = [("Plain body." if content_source == "text/plain" else "Rich body.", None)]
    if process_attachments:
        expected.append(("Separate note.", "outer.eml"))
    assert [(e.text, e.metadata.attached_to_filename) for e in elements] == expected


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [True, False])
@pytest.mark.parametrize("preferred_content", ["usable", "empty", "filtered"])
@pytest.mark.parametrize("in_mixed", [True, False])
def test_parallel_body_preserves_local_element_based_fallback(
    content_source, process_attachments, preferred_content, in_mixed
):
    prefer_html = content_source == "text/html"
    plain = "" if not prefer_html and preferred_content == "empty" else "Plain body."
    html = "<p>Rich body.</p>"
    if prefer_html:
        if preferred_content == "empty":
            html = ""
        elif preferred_content == "filtered":
            html = "<header>Filtered body.</header>"
    wrapper = MIMEMultipart("parallel")
    wrapper.attach(MIMEText(plain))
    wrapper.attach(MIMEText(html, "html"))
    note = MIMEText("Separate note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    wrapper.attach(note)
    message = _mixed(wrapper, _html("Next fragment.")) if in_mixed else wrapper
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    chose_html = (prefer_html and preferred_content == "usable") or not plain
    expected = [("Rich body." if chose_html else "Plain body.", "outer.eml", None)]
    if in_mixed:
        expected.append(("Next fragment.", "outer.eml", None))
    if process_attachments:
        expected.append(("Separate note.", "note.txt", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


def test_parallel_fallback_preserves_selected_subtype_inside_an_alternative():
    message = MIMEMultipart("parallel")
    message.attach(MIMEText("", "html"))
    second = MIMEMultipart("alternative")
    second.attach(_html("Other HTML."))
    second.attach(MIMEText("Plain fallback."))
    message.attach(second)
    elements = partition_email(file=io.BytesIO(message.as_bytes()), languages=["eng"])
    assert [e.text for e in elements] == ["Plain fallback."]


@pytest.mark.parametrize("process_attachments", [False, True])
def test_parallel_fallback_leaves_a_named_inline_file_attached(process_attachments):
    message = MIMEMultipart("parallel")
    message.attach(MIMEText("<header>Filtered.</header>", "html"))
    file = MIMEText("Separate file.")
    file.add_header("Content-Disposition", "inline", filename="notes.txt")
    message.attach(file)
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="message.eml",
        skip_headers_and_footers=True,
        process_attachments=process_attachments,
        languages=["eng"],
    )
    assert [(e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements] == (
        [("Separate file.", "notes.txt", "message.eml")] if process_attachments else []
    )


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("empty_preferred", [False, True])
def test_parallel_sole_named_body_keeps_the_other_rendition_for_fallback(
    content_source, process_attachments, wrapped, empty_preferred
):
    prefer_html = content_source == "text/html"
    plain = MIMEText("" if empty_preferred and not prefer_html else "Plain body.")
    plain.add_header("Content-Disposition", "inline", filename="plain.txt")
    html = MIMEText(
        "<header>Filter.</header>" if empty_preferred and prefer_html else "<p>Rich body.</p>",
        "html",
    )
    html.set_param("name", "rich.html")
    note = MIMEText("Separate enclosure.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    wrapper = MIMEMultipart("parallel")
    for part in (plain, html, note):
        wrapper.attach(part)
    message = _mixed(wrapper) if wrapped else wrapper
    del message["Subject"]
    message["Subject"] = "Outer subject"
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="message.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    selected_html = prefer_html != empty_preferred
    expected = [
        ("Rich body." if selected_html else "Plain body.", "message.eml", "message/rfc822", None)
    ]
    if process_attachments:
        expected.append(("Separate enclosure.", "note.txt", "text/plain", "message.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected
    assert elements[0].metadata.subject == "Outer subject"


@pytest.mark.parametrize("unexpected_error", [False, True])
def test_named_compound_rendition_uses_attachment_error_policy(monkeypatch, unexpected_error):
    from unstructured.partition import email as email_module

    plain = MIMEText("Fallback document.")
    plain.set_param("name", "doc.txt")
    note = MIMEText("Separate enclosure.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    compound = _mixed(_html("Unavailable."), note)
    compound.add_header("Content-Disposition", "inline", filename="doc.eml")
    documents = MIMEMultipart("alternative")
    documents.attach(plain)
    documents.attach(compound)
    message = _mixed(MIMEText("Outer body."), documents)
    error = RuntimeError if unexpected_error else FileNotFoundError

    def fail_html(**kwargs):
        raise error("Attachment delegate unavailable.")

    monkeypatch.setattr(email_module, "partition_html", fail_html)
    options = {
        "file": io.BytesIO(message.as_bytes()),
        "metadata_filename": "outer.eml",
        "languages": ["eng"],
    }
    if unexpected_error:
        with pytest.raises(RuntimeError, match="Attachment delegate unavailable"):
            partition_email(**options)
        return
    elements = partition_email(**options)
    assert [(e.text, e.metadata.attached_to_filename) for e in elements] == [
        ("Outer body.", None),
        ("Fallback document.", "outer.eml"),
        ("Separate enclosure.", "doc.eml"),
    ]


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("usable_preferred", [False, True])
def test_mixed_sole_named_body_consumes_a_file_only_when_needed_for_fallback(
    content_source, process_attachments, wrapped, usable_preferred
):
    prefer_html = content_source == "text/html"
    plain = MIMEText("Plain text." if prefer_html or usable_preferred else "")
    plain.add_header("Content-Disposition", "inline", filename="body.txt")
    html = MIMEText(
        "<header>Filtered.</header>"
        if prefer_html and not usable_preferred
        else "<p>Rich text.</p>",
        "html",
    )
    html.set_param("name", "body.html")
    note = MIMEText("Independent note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    mixed = _mixed(plain, html, note)
    if wrapped:
        message = MIMEMultipart("parallel")
        message.attach(mixed)
    else:
        message = mixed
    del message["Subject"]
    message["Subject"] = "Message subject"
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    body_text = "Rich text." if prefer_html == usable_preferred else "Plain text."
    expected = [(body_text, "outer.eml", "message/rfc822", None)]
    if process_attachments:
        if usable_preferred:
            expected.append(
                ("Plain text.", "body.txt", "text/plain", "outer.eml")
                if prefer_html
                else ("Rich text.", "body.html", "text/html", "outer.eml")
            )
        expected.append(("Independent note.", "note.txt", "text/plain", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
        for e in elements
    ] == expected
    assert elements[0].metadata.subject == "Message subject"


def test_fallback_used_inside_attached_compound_is_not_emitted_again():
    html = MIMEText("<header>Filtered.</header>", "html")
    html.set_param("name", "rich.html")
    plain = MIMEText("Compound body.")
    plain.set_param("name", "plain.txt")
    note = MIMEText("Independent note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    document = _mixed(html, plain, note)
    document.add_header("Content-Disposition", "inline", filename="document.eml")
    message = _mixed(MIMEText("Outer body."), document)
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    assert [(e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements] == [
        ("Outer body.", "outer.eml", None),
        ("Compound body.", "document.eml", "outer.eml"),
        ("Independent note.", "note.txt", "document.eml"),
    ]


@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
def test_alternative_promotes_the_complete_compound_body_plan(content_source, process_attachments):
    prefer_html = content_source == "text/html"
    plain = MIMEText("Plain fallback." if prefer_html else "")
    plain.set_param("name", "body.txt")
    html = MIMEText(
        "<header>Filtered.</header>" if prefer_html else "<p>HTML fallback.</p>", "html"
    )
    html.set_param("name", "body.html")
    note = MIMEText("Independent note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    compound = _mixed(plain, html, note)
    compound.add_header("Content-Disposition", "inline", filename="doc.eml")
    message = MIMEMultipart("alternative")
    message.attach(MIMEText("", "html" if prefer_html else "plain"))
    message.attach(compound)
    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        content_source=content_source,
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )
    expected = [("Plain fallback." if prefer_html else "HTML fallback.", "outer.eml", None)]
    if process_attachments:
        expected.append(("Independent note.", "note.txt", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("disposition", ["inline", "attachment", None])
@pytest.mark.parametrize("outer_empty", [False, True])
def test_parallel_branch_requires_its_fallback_to_be_body_content(
    content_source, process_attachments, disposition, outer_empty
):
    preferred = "html" if content_source == "text/html" else "plain"
    other = "plain" if preferred == "html" else "html"

    def text_part(value, subtype):
        return MIMEText(f"<p>{value}</p>" if subtype == "html" else value, subtype)

    outer = MIMEMultipart("parallel")
    outer.attach(text_part("" if outer_empty else "Outer body.", preferred))
    nested = MIMEMultipart("mixed")
    # These ordinary message headers let automatic file dispatch recognize the enclosed email.
    del nested["Content-Type"]
    del nested["MIME-Version"]
    nested["Date"] = "Thu, 1 Jan 2026 12:00:00 +0000"
    nested["Message-ID"] = "<nested@example.org>"
    nested["Subject"] = "Nested document"
    nested["From"] = "sender@example.org"
    nested["To"] = "reader@example.org"
    nested["MIME-Version"] = "1.0"
    nested["Content-Type"] = "multipart/mixed"
    nested.attach(text_part("Nested body.", preferred))
    note = text_part("Other text.", other)
    if disposition:
        note.add_header(
            "Content-Disposition",
            disposition,
            filename="note.txt" if other == "plain" else "note.html",
        )
    nested.attach(note)
    outer.attach(nested)
    options = {
        "metadata_filename": "outer.eml",
        "content_source": content_source,
        "process_attachments": process_attachments,
        "languages": ["eng"],
    }
    data = outer.as_bytes()
    direct = partition_email(file=io.BytesIO(data), **options)
    automatic = partition(file=io.BytesIO(data), content_type="message/rfc822", **options)
    expected = [] if outer_empty else [("Outer body.", "outer.eml", None)]
    if disposition is None:
        if outer_empty:
            expected.extend(
                [("Nested body.", "outer.eml", None), ("Other text.", "outer.eml", None)]
            )
    elif process_attachments:
        expected.extend(
            [("Nested body.", None, "outer.eml"), ("Other text.", note.get_filename(), None)]
        )
    for elements in (direct, automatic):
        assert [
            (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
        ] == expected


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("primary_usable", [True, False])
@pytest.mark.parametrize("inside_attachment", [False, True])
def test_promoted_compound_keeps_each_descendant_in_one_role(
    content_source, process_attachments, primary_usable, inside_attachment
):
    prefer_html = content_source == "text/html"
    preferred, other = ("html", "plain") if prefer_html else ("plain", "html")
    primary = MIMEText(
        "Preferred body."
        if primary_usable
        else ("<header>Filtered.</header>" if prefer_html else ""),
        preferred,
    )
    primary.set_param("name", "primary.html" if prefer_html else "primary.txt")
    fallback = MIMEText("<p>Named fallback.</p>" if other == "html" else "Named fallback.", other)
    fallback.set_param("name", "fallback.html" if other == "html" else "fallback.txt")
    note = MIMEText("Independent note.")
    note.add_header("Content-Disposition", "attachment", filename="note.txt")
    compound = _mixed(MIMEText("Compound body.", preferred), fallback, note)
    compound.add_header("Content-Disposition", "inline", filename="fallback.eml")
    message = _mixed(primary, compound)
    if inside_attachment:
        message.add_header("Content-Disposition", "inline", filename="inner.eml")
        message = _mixed(MIMEText("Outer message."), message)
    options = {
        "metadata_filename": "outer.eml",
        "content_source": content_source,
        "process_attachments": process_attachments,
        "skip_headers_and_footers": True,
        "languages": ["eng"],
    }
    direct = partition_email(file=io.BytesIO(message.as_bytes()), **options)
    automatic = partition(
        file=io.BytesIO(message.as_bytes()), content_type="message/rfc822", **options
    )
    name, owner = ("inner.eml", "outer.eml") if inside_attachment else ("outer.eml", None)
    expected = (
        [("Outer message.", "outer.eml", "message/rfc822", None)] if inside_attachment else []
    )
    if not inside_attachment or process_attachments:
        if primary_usable:
            expected.append(("Preferred body.", name, "message/rfc822", owner))
            if process_attachments:
                expected.extend(
                    [
                        ("Compound body.", "fallback.eml", "message/rfc822", name),
                        (
                            "Named fallback.",
                            fallback.get_filename(),
                            f"text/{other}",
                            "fallback.eml",
                        ),
                        ("Independent note.", "note.txt", "text/plain", "fallback.eml"),
                    ]
                )
        else:
            expected.extend(
                [
                    ("Compound body.", name, "message/rfc822", owner),
                    ("Named fallback.", name, "message/rfc822", owner),
                ]
            )
            if process_attachments:
                expected.append(("Independent note.", "note.txt", "text/plain", name))
    for elements in (direct, automatic):
        assert [
            (e.text, e.metadata.filename, e.metadata.filetype, e.metadata.attached_to_filename)
            for e in elements
        ] == expected


@pytest.mark.parametrize("process_attachments", [False, True])
def test_signed_mixed_content_keeps_its_anonymous_body_and_gates_named_html(process_attachments):
    named = _html("Named file.")
    named.set_param("name", "note.html")
    wrapper = MIMEMultipart("signed")
    wrapper.attach(_mixed(MIMEText("Anonymous signed body."), named))
    wrapper.attach(MIMEApplication(b"", _subtype="pgp-signature"))
    elements = partition_email(
        file=io.BytesIO(wrapper.as_bytes()),
        metadata_filename="wrapper.eml",
        process_attachments=process_attachments,
        languages=["eng"],
    )
    expected = [("Anonymous signed body.", "wrapper.eml", None)]
    if process_attachments:
        expected.append(("Named file.", "note.html", "wrapper.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


@pytest.mark.parametrize("wrapper", ["signed", "related"])
def test_named_primary_remains_the_body_of_a_wrapper(wrapper):
    body = MIMEText("Named primary.")
    body.add_header("Content-Disposition", "inline", filename="named.txt")
    container = MIMEMultipart(wrapper)
    container.attach(body)
    if wrapper == "signed":
        container.attach(MIMEApplication(b"", _subtype="pgp-signature"))
    message = _mixed(container, _html("Outer continuation.")) if wrapper == "related" else container
    elements = partition_email(file=io.BytesIO(message.as_bytes()), process_attachments=False)
    assert [e.text for e in elements] == (
        ["Named primary.", "Outer continuation."] if wrapper == "related" else ["Named primary."]
    )


@pytest.mark.parametrize("content_source", ["text/plain", "text/html"])
@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("file_first", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_partition_email_separates_named_inline_files(
    content_source: str, process_attachments: bool, file_first: bool, nested: bool
):
    body = MIMEText("Read this body.")
    txt = MIMEText("Read the text file.")
    txt.add_header("Content-Disposition", "inline", filename="notes.txt")
    html = _html("Read the HTML file.")
    html.set_param("name", "notes.html")

    files = [_mixed(html, txt)] if nested else [html, txt]
    children = [*files, body] if file_first else [body, *files]
    elements = partition_email(
        file=io.BytesIO(_mixed(*children, MIMEText("The footer.")).as_bytes()),
        content_source=content_source,
        metadata_filename="outer.eml",
        process_attachments=process_attachments,
    )

    expected = [
        ("Read this body.", "outer.eml", None, "message/rfc822"),
        ("The footer.", "outer.eml", None, "message/rfc822"),
    ]
    if process_attachments:
        expected += [
            ("Read the HTML file.", "notes.html", "outer.eml", "text/html"),
            ("Read the text file.", "notes.txt", "outer.eml", "text/plain"),
        ]
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename, e.metadata.filetype)
        for e in elements
    ] == expected


@pytest.mark.parametrize("process_attachments", [False, True])
@pytest.mark.parametrize("has_html_continuation", [False, True])
def test_alternative_fallback_respects_mixed_body_and_attachment_boundaries(
    process_attachments: bool, has_html_continuation: bool
):
    note = MIMEText("Attached note.")
    note.add_header("Content-Disposition", "inline", filename="note.txt")
    html = _mixed(MIMEText("<header>Removed banner.</header>", "html"), note)
    if has_html_continuation:
        html.attach(_html("Later HTML fragment."))
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText("Plain fallback."))
    alternative.attach(html)
    message = _mixed(_html("Introduction."), alternative, _html("Outer continuation."))

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        metadata_filename="outer.eml",
        process_attachments=process_attachments,
        skip_headers_and_footers=True,
        languages=["eng"],
    )

    expected = [
        ("Introduction.", "outer.eml", None),
        ("Later HTML fragment." if has_html_continuation else "Plain fallback.", "outer.eml", None),
        ("Outer continuation.", "outer.eml", None),
    ]
    if process_attachments:
        expected.append(("Attached note.", "note.txt", "outer.eml"))
    assert [
        (e.text, e.metadata.filename, e.metadata.attached_to_filename) for e in elements
    ] == expected


def test_partition_email_keeps_a_named_primary_body_when_no_anonymous_body_exists():
    body = MIMEText("This is the named primary body.")
    body.add_header("Content-Disposition", "inline", filename="body.txt")
    elements = partition_email(
        file=io.BytesIO(_mixed(body).as_bytes()),
        metadata_filename="outer.eml",
        process_attachments=False,
    )
    assert [(e.text, e.metadata.filename) for e in elements] == [
        ("This is the named primary body.", "outer.eml")
    ]


@pytest.mark.parametrize("container", ["mixed", "alternative"])
@pytest.mark.parametrize("image_filename", [None, "logo.gif"])
def test_partition_email_preserves_nested_related_text_without_dispatching_cid_images(
    container: str, image_filename: str | None, caplog: LogCaptureFixture, request: FixtureRequest
):
    message = MIMEMultipart(container)
    message.attach(_related_body("The HTML body.", image_filename))
    message.attach(MIMEText("A plain fragment."))
    delegate = function_mock(request, "unstructured.partition.auto.partition", wraps=partition)
    if container == "mixed":
        note = MIMEText("Read the note.")
        note.add_header("Content-Disposition", "attachment", filename="note.txt")
        message.attach(note)
    elements = partition_email(file=io.BytesIO(message.as_bytes()), process_attachments=True)
    expected = (
        ["The HTML body.", "A plain fragment.", "Read the note."]
        if container == "mixed"
        else ["The HTML body."]
    )
    assert [e.text for e in elements] == expected
    assert "Skipping attachment" not in caplog.text
    assert [c.kwargs["metadata_filename"] for c in delegate.call_args_list] == (
        ["note.txt"] if container == "mixed" else []
    )


@pytest.mark.parametrize("chunking_strategy", [None, "basic"])
@pytest.mark.parametrize("unique_element_ids", [False, True])
def test_partition_email_assigns_ids_across_parts(
    chunking_strategy: str | None, unique_element_ids: bool
):
    html = "<html><body><h1>Status</h1><p>This is the current status.</p></body></html>"
    message = _mixed(MIMEText(html, "html"), MIMEText(html, "html"))
    for _ in range(2):
        attachment = MIMEText(html, "html")
        attachment.add_header("Content-Disposition", "attachment", filename="same.html")
        message.attach(attachment)
    data = message.as_bytes()

    def read() -> list[Element]:
        return partition_email(
            file=io.BytesIO(data),
            metadata_filename="outer.eml",
            languages=["eng"],
            chunking_strategy=chunking_strategy,
            unique_element_ids=unique_element_ids,
        )

    elements = read()
    if chunking_strategy:
        assert [e.text for e in elements] == ["Status\n\nThis is the current status."] * 4
    else:
        assert [e.text for e in elements] == ["Status", "This is the current status."] * 4
        assert [e.metadata.parent_id for e in elements[1::2]] == [e.id for e in elements[::2]]
    ids = [e.id for e in elements]
    assert len(set(ids)) == len(ids)
    second_ids = [e.id for e in read()]
    if unique_element_ids:
        assert set(ids).isdisjoint(second_ids)
    else:
        assert ids == second_ids


def test_partition_email_from_filename_malformed_encoding():
    elements = partition_email(filename=example_doc_path("eml/fake-email-malformed-encoding.eml"))
    assert elements == EXPECTED_OUTPUT


# -- format=flowed (RFC 3676) ----------------------------------------------------------------------


def _flowed_email(body: str, params: str = "format=flowed") -> io.BytesIO:
    content_type = f"text/plain; charset=utf-8; {params}"
    return io.BytesIO(f"MIME-Version: 1.0\r\nContent-Type: {content_type}\r\n\r\n{body}".encode())


def test_partition_email_joins_the_wrapped_lines_of_flowed_text():
    file = _flowed_email("Hi Sam, \r\nthe room moved \r\nto B12.\r\n\r\nSee you there.\r\n")

    assert [e.text for e in partition_email(file=file)] == [
        "Hi Sam, the room moved to B12.",
        "See you there.",
    ]


def test_partition_email_keeps_a_url_wrapped_in_flowed_text_whole():
    """With `delsp=yes`, as Apple Mail sends, the space before each wrap is not part of the text."""
    file = _flowed_email(
        "Get it from https://example.com/reports/2026/ \r\nq4-summary.pdf before the call.\r\n",
        params="delsp=yes; format=flowed",
    )

    assert [e.text for e in partition_email(file=file)] == [
        "Get it from https://example.com/reports/2026/q4-summary.pdf before the call."
    ]


def test_partition_email_keeps_a_list_after_a_wrapped_paragraph_as_separate_elements():
    wrapped = "".join(f"This is line {i} of a long update \r\n" for i in range(15))
    file = _flowed_email(
        f"{wrapped}about the project.\r\n\r\n"
        "Action items:\r\n- Book the room for Friday\r\n- Send the agenda to Sam\r\n"
    )

    elements = partition_email(file=file)

    assert [e.text for e in elements[1:]] == [
        "Action items:",
        "Book the room for Friday",
        "Send the agenda to Sam",
    ]
    assert [e.category for e in elements[2:]] == ["ListItem", "ListItem"]


_FLOWED_SHORT_LINES = (
    "Report is here: \r\nhttps://example.com/x now\r\n"
    "Phone: 555-1234\r\nRoom: B12\r\n\r\nThanks\r\n"
)


def test_partition_email_keeps_short_lines_after_a_wrapped_line_separate():
    elements = partition_email(file=_flowed_email(_FLOWED_SHORT_LINES))

    assert [e.text for e in elements] == [
        "Report is here: https://example.com/x now",
        "Phone: 555-1234",
        "Room: B12",
        "Thanks",
    ]


def test_partition_email_uses_the_paragraph_grouper_of_the_caller_for_flowed_text():
    elements = partition_email(
        file=_flowed_email(_FLOWED_SHORT_LINES), paragraph_grouper=group_broken_paragraphs
    )

    assert [e.text for e in elements] == [
        "Report is here: https://example.com/x now Phone: 555-1234 Room: B12",
        "Thanks",
    ]


def test_partition_email_does_not_join_lines_of_text_that_is_not_flowed():
    file = _flowed_email("Room \r\nB12 \r\n", params="format=fixed")

    assert [e.text for e in partition_email(file=file)] == ["Room", "B12"]


@pytest.mark.parametrize(
    ("text", "expected_value"),
    [
        # -- quoted lines are joined within a quote depth, not across depths --
        ("> one \n> two\n>> three \n> four", "> one two\n>> three \n> four"),
        # -- a signature separator ends in a space but isn't wrapped --
        ("Bye \n-- \nAnn \nLee", "Bye \n-- \nAnn Lee"),
        # -- a blank line ends the paragraph --
        ("one \n\ntwo", "one \n\ntwo"),
        # -- as does a line of only spaces --
        ("one \n   \ntwo", "one \n\ntwo"),
        # -- the extra space before a line starting with "From " or ">" is removed --
        (" From here \non", "From here on"),
        (" >5 items \nleft", ">5 items left"),
        ("one \r\ntwo\r\nthree", "one two\nthree"),
    ],
)
def test_unwrap_flowed_text(text: str, expected_value: str):
    assert _unwrap_flowed_text(text, delete_space=False) == expected_value


# -- error behaviors -----------------------------------------------------------------------------


def test_partition_email_raises_when_no_message_source_is_specified():
    with pytest.raises(ValueError, match="no document specified; either a `filename` or `file`"):
        partition_email()


def test_partition_email_raises_with_invalid_content_type():
    with pytest.raises(ValueError, match="'application/json' is not a valid value for content_s"):
        partition_email(example_doc_path("eml/fake-email.eml"), content_source="application/json")


# -- .metadata -----------------------------------------------------------------------------------


def test_partition_email_augments_message_body_elements_with_email_metadata():
    elements = partition_email(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))

    assert all(
        e.metadata.bcc_recipient == ["John <john@example.com>", "Mary <mary@example.com>"]
        for e in elements
    )
    assert all(
        e.metadata.cc_recipient == ["Tom <tom@example.com>", "Alice <alice@example.com>"]
        for e in elements
    )
    assert all(e.metadata.email_message_id == "2143658709@example.com" for e in elements)
    assert all(e.metadata.sent_from == ["sender@example.com"] for e in elements)
    assert all(
        e.metadata.sent_to == ["Bob <bob@example.com>", "Sue <sue@example.com>"] for e in elements
    )
    assert all(e.metadata.subject == "Example Plain-Text MIME Message" for e in elements)


def test_partition_email_keeps_non_ascii_display_names_readable():
    # -- mail clients write a non-ASCII display name as an RFC 2047 encoded-word, which
    # -- `email.utils.formataddr()` would produce again, e.g. "=?utf-8?b?5byg5Lyf?=" for "张伟" --
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = "José García <jose@ejemplo.es>"
    msg["To"] = "张伟 <zhang@example.cn>, Jürgen Müller <juergen@beispiel.de>"
    msg["Cc"] = '"Müller, Jürgen" <j.mueller@beispiel.de>'
    msg["Bcc"] = "Zoë <zoe@example.com>"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["José García <jose@ejemplo.es>"]
    assert element.metadata.sent_to == [
        "张伟 <zhang@example.cn>",
        "Jürgen Müller <juergen@beispiel.de>",
    ]
    assert element.metadata.cc_recipient == ['"Müller, Jürgen" <j.mueller@beispiel.de>']
    assert element.metadata.bcc_recipient == ["Zoë <zoe@example.com>"]


def test_partition_email_accepts_non_ascii_addresses():
    # -- RFC 6532 allows UTF-8 in addresses; `email.utils.formataddr()` raises on them --
    msg = EmailMessage(policy=email.policy.SMTPUTF8)
    msg["From"] = "José <josé@ejemplo.es>"
    msg["To"] = "Jürgen <jürgen@beispiel.de>, alice@example.com"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["José <josé@ejemplo.es>"]
    assert element.metadata.sent_to == ["Jürgen <jürgen@beispiel.de>", "alice@example.com"]


def test_partition_email_drops_the_empty_entry_of_an_address_group():
    # -- RFC 5322 group syntax: "undisclosed-recipients:;" names a group with no members --
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "undisclosed-recipients:;"
    msg["Cc"] = "Team: bob@example.com, carol@example.com;"
    msg["Bcc"] = "undisclosed-recipients:;"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["alice@example.com"]
    assert element.metadata.sent_to is None
    assert element.metadata.cc_recipient == ["bob@example.com", "carol@example.com"]
    assert element.metadata.bcc_recipient is None


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_email_from_filename_gets_filename_metadata_from_file_path():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))

    assert all(e.metadata.filename == "fake-email.eml" for e in elements)
    assert all(e.metadata.file_directory == example_doc_path("eml") for e in elements)


def test_partition_email_from_file_gets_filename_metadata_None():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f)

    assert all(e.metadata.filename is None for e in elements)
    assert all(e.metadata.file_directory is None for e in elements)


def test_partition_email_from_filename_prefers_metadata_filename():
    elements = partition_email(
        example_doc_path("eml/fake-email.eml"), metadata_filename="a/b/c.eml"
    )

    assert all(e.metadata.filename == "c.eml" for e in elements)
    assert all(e.metadata.file_directory == "a/b" for e in elements)


def test_partition_email_from_file_prefers_metadata_filename():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f, metadata_filename="d/e/f.eml")

    assert all(e.metadata.filename == "f.eml" for e in elements)
    assert all(e.metadata.file_directory == "d/e" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_email_gets_the_EML_MIME_type_in_metadata_filetype_for_message_body_elements():
    EML_MIME_TYPE = "message/rfc822"
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.filetype == EML_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{EML_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.languages -------------------------------------------------------------------------


def test_partition_email_element_metadata_has_languages():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.languages == ["eng"] for e in elements)


def test_partition_email_respects_languages_arg():
    elements = partition_email(example_doc_path("eml/fake-email.eml"), languages=["deu"])
    assert all(element.metadata.languages == ["deu"] for element in elements)


def test_partition_eml_respects_detect_language_per_element():
    elements = partition_email(
        example_doc_path("language-docs/eng_spa_mult.eml"),
        detect_language_per_element=True,
    )
    # languages other than English and Spanish are detected by this partitioner,
    # so this test is slightly different from the other partition tests
    langs = {e.metadata.languages[0] for e in elements if e.metadata.languages is not None}

    assert "eng" in langs
    assert "spa" in langs


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_email_from_file_path_gets_last_modified_from_Date_header():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.last_modified == "2022-12-16T22:04:16+00:00" for e in elements)


def test_partition_email_from_file_gets_last_modified_from_Date_header():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f)

    assert all(e.metadata.last_modified == "2022-12-16T22:04:16+00:00" for e in elements)


def test_partition_email_from_file_path_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    elements = partition_email(
        example_doc_path("eml/fake-email.eml"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_email_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# -- chunking ------------------------------------------------------------------------------------


def test_partition_email_chunks_when_so_instructed():
    """Note it's actually the delegate partitioners that do the chunking."""
    elements = partition_email(example_doc_path("eml/fake-email.txt"))
    chunks = partition_email(example_doc_path("eml/fake-email.txt"), chunking_strategy="by_title")
    separately_chunked_chunks = chunk_by_title(elements)

    assert all(isinstance(c, (CompositeElement, Table, TableChunk)) for c in chunks)
    assert chunks != elements
    assert chunks == separately_chunked_chunks


def test_partition_email_chunks_attachments_too():
    chunks = partition_email(
        example_doc_path("eml/fake-email-attachment.eml"),
        chunking_strategy="by_title",
        process_attachments=True,
    )

    assert len(chunks) == 2
    assert all(isinstance(c, CompositeElement) for c in chunks)
    attachment_chunk = chunks[-1]
    assert attachment_chunk.text == "Hey this is a fake attachment!"
    assert attachment_chunk.metadata.filename == "fake-attachment.txt"
    assert attachment_chunk.metadata.attached_to_filename == "fake-email-attachment.eml"
    assert all(c.metadata.last_modified == "2022-12-23T18:08:48+00:00" for c in chunks)


# -- attachments ---------------------------------------------------------------------------------


def test_partition_email_also_partitions_attachments_when_so_instructed():
    elements = partition_email(
        example_doc_path("eml/email-equals-attachment-filename.eml"), process_attachments=True
    )

    assert elements == [
        NarrativeText("Below is an example of an odd filename"),
        Title("Odd filename"),
    ]


def test_partition_email_can_process_attachments():
    elements = partition_email(
        example_doc_path("eml/fake-email-attachment.eml"), process_attachments=True
    )

    assert elements == [
        Text("Hello!"),
        NarrativeText("Here's the attachments!"),
        NarrativeText("It includes:"),
        ListItem("Lots of whitespace"),
        ListItem("Little to no content"),
        ListItem("and is a quick read"),
        Text("Best,"),
        Text("Mallori"),
        NarrativeText("Hey this is a fake attachment!"),
    ]
    assert all(e.metadata.last_modified == "2022-12-23T18:08:48+00:00" for e in elements)
    attachment_element = elements[-1]
    assert attachment_element.text == "Hey this is a fake attachment!"
    assert attachment_element.metadata.filename == "fake-attachment.txt"
    assert attachment_element.id == "5c87a02d321430d72d6a3ce538e9dd45"
    assert attachment_element.metadata.attached_to_filename == "fake-email-attachment.eml"


def test_partition_email_silently_skips_attachments_it_cannot_partition():
    """Attachments that raise EXPECTED_ATTACHMENT_ERRORS (e.g. ImportError) are skipped."""
    from unittest.mock import patch

    with patch("unstructured.partition.auto.partition") as mock_partition:
        mock_partition.side_effect = ImportError("No module named 'whisper'")
        elements = partition_email(
            example_doc_path("eml/mime-attach-mp3.eml"), process_attachments=True
        )

    # -- No exception; attachment skipped (ImportError is in EXPECTED_ATTACHMENT_ERRORS). --
    assert elements == [
        # -- the email body is partitioned --
        NarrativeText("This is an email with an MP3 attachment."),
        # -- no elements appear for the attachment --
    ]


def test_partition_email_does_not_raise_on_multipart_attachment():
    """A multipart/* "attachment" (e.g. a PGP/MIME-signed forwarded message) must not crash.

    `email.contentmanager` has no `get_content()` handler for any `multipart/*` content-type, so
    without special-casing this in `_AttachmentPartitioner._file_bytes`, resolving such an
    attachment's bytes raises `KeyError` -- crashing the whole `partition_email()` call instead
    of gracefully processing or skipping just that one attachment. Regression test for #3922.

    The fixture's attachment is itself a genuine boundary-bearing `multipart/signed` MIME part
    (a PGP-signed forwarded message), so this also guards a second, subtler bug: serializing
    that part verbatim (with its own `Content-Disposition: attachment` header intact) and
    re-parsing it as a new root message made `EmailMessage.get_body()` skip it entirely, i.e.
    the attachment partitioned to zero elements instead of surfacing its signed body text.
    """
    elements = partition_email(
        example_doc_path("eml/mime-attach-multipart-signed.eml"), process_attachments=True
    )

    # -- No exception; the outer email body is partitioned ... --
    assert elements[0] == NarrativeText("This is the main email body.")
    # -- ... and the signed attachment's own body is also partitioned, not silently dropped. --
    assert elements[1] == NarrativeText("This is the signed forwarded message body.")
    assert elements[1].metadata.filename == "signed-message.eml"
    assert elements[1].metadata.attached_to_filename == "mime-attach-multipart-signed.eml"


def test_partition_email_partitions_the_messages_of_a_multipart_digest():
    """Each part of a `multipart/digest` is a `message/rfc822` part, i.e. an email in its own right.

    `get_content()` returns an `EmailMessage` for such a part, not `str` or `bytes`.
    """
    elements = partition_email(
        example_doc_path("eml/mime-multipart-digest.eml"), process_attachments=True
    )

    assert elements == [
        NarrativeText("This is the first message in the digest."),
        NarrativeText("This is the second message in the digest."),
        NarrativeText("This is the third message in the digest."),
    ]
    assert [e.metadata.subject for e in elements] == [
        "First Message",
        "Second Message",
        "Third Message",
    ]
    assert all(e.metadata.attached_to_filename == "mime-multipart-digest.eml" for e in elements)


def test_partition_email_partitions_a_message_forwarded_as_an_attachment():
    forwarded = EmailMessage()
    forwarded.set_content("Are we still on for lunch tomorrow at noon?")
    # -- these headers follow "Content-Type:", so libmagic alone would take this for plain text --
    forwarded["From"] = "alice@example.com"
    forwarded["To"] = "bob@example.com"
    forwarded["Subject"] = "Lunch"
    msg = EmailMessage()
    msg.set_content("See the message below.")
    msg.add_attachment(forwarded)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    assert elements == [
        NarrativeText("See the message below."),
        NarrativeText("Are we still on for lunch tomorrow at noon?"),
    ]
    assert elements[1].metadata.subject == "Lunch"
    assert elements[1].metadata.sent_from == ["alice@example.com"]


# -- a PNG signature, then a bare CR, a bare LF, a CRLF and non-ASCII bytes --
ATTACHMENT_BYTES = b"\x89PNG\r\n\x1a\n" + b"a\rb\nc\r\nd" + "é".encode()


@pytest.mark.parametrize(
    "file_name",
    [
        # -- email > level-1.eml > attachment --
        "binary-1.png",
        "7bit-1.png",
        "base64-1.png",
        # -- email > level-1.eml > level-2.eml > attachment --
        "binary-2.png",
        "7bit-2.png",
        "base64-2.png",
    ],
)
def test_partition_email_passes_on_the_exact_bytes_of_an_attachment_of_an_attached_email(
    request: FixtureRequest, nested_attached_emails: io.BytesIO, file_name: str
):
    """A non-Base64 attachment keeps its CR and LF bytes, whatever its Content-Transfer-Encoding.

    They are data in such a part, not line breaks, as when its email is partitioned on its own.
    The Base64-encoded attachments are the control.
    """
    received: dict[str | None, bytes] = {}

    def partition_(file: IO[bytes], **kwargs: Any) -> list[Element]:
        received[kwargs["metadata_filename"]] = file.read()
        file.seek(0)
        # -- partition an attached email for real, so its own attachments get here too --
        if kwargs.get("content_type") == "message/rfc822":
            return partition(file=file, **kwargs)
        return []

    function_mock(request, "unstructured.partition.auto.partition", side_effect=partition_)

    partition_email(file=nested_attached_emails, process_attachments=True)

    assert received[file_name] == ATTACHMENT_BYTES


def test_partition_email_skips_a_WEBP_attachment_when_image_dependencies_are_not_installed(
    request: FixtureRequest, caplog: LogCaptureFixture, webp_attachment_email: io.BytesIO
):
    # -- a WEBP partitioner cached by an earlier test would bypass the dependency check --
    _PartitionerLoader._partitioners.pop(FileType.WEBP, None)
    function_mock(
        request,
        "unstructured.partition.auto.dependency_exists",
        side_effect=lambda pkg_name: pkg_name != "unstructured_inference",
    )

    elements = partition_email(file=webp_attachment_email, process_attachments=True)

    assert elements == [NarrativeText("This is an email with a WEBP attachment.")]
    # -- the image partitioner's dependency check skipped it, so it was detected as an image --
    assert "Skipping attachment DA-1p.webp: ImportError: partition_image()" in caplog.text


def test_partition_email_partitions_a_WEBP_attachment_with_partition_image(
    request: FixtureRequest, webp_attachment_email: io.BytesIO
):
    pytest.importorskip("unstructured_inference")
    # -- stub out layout inference and OCR; this test covers routing and metadata --
    function_mock(
        request,
        "unstructured.partition.image.partition_pdf_or_image",
        return_value=[Title("Scanned page")],
    )

    elements = partition_email(
        file=webp_attachment_email,
        metadata_filename="webp-attachment.eml",
        process_attachments=True,
    )

    assert elements == [
        NarrativeText("This is an email with a WEBP attachment."),
        Title("Scanned page"),
    ]
    attachment_element = elements[-1]
    assert attachment_element.metadata.filetype == "image/webp"
    assert attachment_element.metadata.filename == "DA-1p.webp"
    assert attachment_element.metadata.attached_to_filename == "webp-attachment.eml"


# ================================================================================================
# ISOLATED UNIT TESTS
# ================================================================================================


class DescribeEmailPartitionerOptions:
    """Unit-test suite for `unstructured.partition.email.EmailPartitioningContext` objects."""

    # -- .load() ---------------------------------

    def it_provides_a_validating_constructor(self, ctx_args: dict[str, Any]):
        ctx_args["file_path"] = example_doc_path("eml/fake-email.eml")

        ctx = EmailPartitioningContext.load(**ctx_args)

        assert isinstance(ctx, EmailPartitioningContext)

    def but_it_raises_when_no_source_document_was_specified(self, ctx_args: dict[str, Any]):
        with pytest.raises(ValueError, match="no document specified; either a `filename` or `fi"):
            EmailPartitioningContext.load(**ctx_args)

    def and_it_raises_when_a_file_open_for_reading_str_is_used(self, ctx_args: dict[str, Any]):
        ctx_args["file"] = io.StringIO("abcdefg")
        with pytest.raises(ValueError, match="file object must be opened in binary mode"):
            EmailPartitioningContext.load(**ctx_args)

    def and_it_raises_when_an_invalid_content_source_is_specified(self, ctx_args: dict[str, Any]):
        ctx_args["file_path"] = example_doc_path("eml/fake-email.eml")
        ctx_args["content_source"] = "application/json"

        with pytest.raises(ValueError, match="'application/json' is not a valid value for conte"):
            EmailPartitioningContext.load(**ctx_args)

    # -- .bcc_addresses --------------------------

    def it_provides_access_to_the_Bcc_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.bcc_addresses == ["John <john@example.com>", "Mary <mary@example.com>"]

    def but_it_returns_None_when_there_are_no_Bcc_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.bcc_addresses is None

    # -- .body_part ------------------------------

    def it_returns_the_html_body_part_when_there_is_one_by_default(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-different-plain-html.eml"))

        body_part = ctx.body_part

        assert isinstance(body_part, EmailMessage)
        content = body_part.get_content()
        assert isinstance(content, str)
        assert content.startswith("<!DOCTYPE html>")

    def but_it_returns_the_plain_text_body_part_when_there_is_one_when_so_requested(self):
        ctx = EmailPartitioningContext(
            example_doc_path("eml/mime-different-plain-html.eml"), content_source="text/plain"
        )

        body_part = ctx.body_part

        assert isinstance(body_part, EmailMessage)
        content = body_part.get_content()
        assert isinstance(content, str)
        assert content.startswith("This is the text/plain part.")

    def and_it_returns_None_when_the_email_has_no_body(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-body.eml"))
        assert ctx.body_part is None

    # -- .body_parts -----------------------------

    def it_returns_just_the_body_part_when_the_body_is_in_one_part(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-different-plain-html.eml"))
        assert ctx.body_parts == [ctx.body_part]

    def and_it_returns_every_inline_part_of_a_body_split_by_an_inline_attachment(self):
        ctx = EmailPartitioningContext(
            example_doc_path("eml/mime-html-split-by-inline-attachment.eml")
        )

        contents = [part.get_content() for part in ctx.body_parts]

        assert len(contents) == 2
        assert "Here is the report." in contents[0]
        assert "Let me know what you think." in contents[1]

    def and_it_returns_the_plain_text_part_alone_when_that_is_preferred(self):
        ctx = EmailPartitioningContext(
            example_doc_path("eml/mime-html-split-by-inline-attachment.eml"),
            content_source="text/plain",
        )
        assert ctx.body_parts == [ctx.body_part]

    def and_it_returns_no_parts_when_the_email_has_no_body(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-body.eml"))
        assert ctx.body_parts == []

    # -- .cc_addresses ---------------------------

    def it_provides_access_to_the_Cc_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.cc_addresses == ["Tom <tom@example.com>", "Alice <alice@example.com>"]

    def but_it_returns_None_when_there_are_no_Cc_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.cc_addresses is None

    # -- .content_type_preference ----------------

    @pytest.mark.parametrize(
        ("content_source", "expected_value"),
        [
            ("text/html", ("html", "plain")),
            ("text/plain", ("plain", "html")),
        ],
    )
    def it_knows_whether_the_caller_prefers_the_HTML_or_plain_text_body(
        self, content_source: str, expected_value: tuple[str, ...]
    ):
        ctx = EmailPartitioningContext(content_source=content_source)
        assert ctx.content_type_preference == expected_value

    def and_it_defaults_to_preferring_the_HTML_body(self):
        ctx = EmailPartitioningContext()
        assert ctx.content_type_preference == ("html", "plain")

    # -- .from -----------------------------------

    def it_knows_the_From_address_of_the_email(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-simple.eml"))
        assert ctx.from_address == "sender@example.com"

    # -- .message_id -----------------------------

    def it_provides_access_to_the_Message_ID_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-simple.eml"))
        assert ctx.message_id == "1234567890@example.com"

    def but_it_returns_None_when_there_is_no_Message_ID_header(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.message_id is None

    # -- .metadata_file_path ---------------------

    def it_uses_the_metadata_file_path_arg_value_when_one_was_provided(self):
        ctx = EmailPartitioningContext(metadata_file_path="a/b/c.eml")
        assert ctx.metadata_file_path == "a/b/c.eml"

    def and_it_uses_the_file_path_arg_value_when_metadata_file_path_was_not_provided(self):
        ctx = EmailPartitioningContext(file_path="x/y/z.eml")
        assert ctx.metadata_file_path == "x/y/z.eml"

    def and_it_returns_None_when_neither_file_path_was_provided(self):
        ctx = EmailPartitioningContext()
        assert ctx.metadata_file_path is None

    # -- .metadata_last_modified -----------------

    def it_uses_the_metadata_last_modified_arg_value_when_one_was_provided(self):
        metadata_last_modified = "2023-04-08T12:18:07"
        ctx = EmailPartitioningContext(metadata_last_modified=metadata_last_modified)
        assert ctx.metadata_last_modified == metadata_last_modified

    def and_it_uses_the_msg_Date_header_date_when_metadata_last_modified_was_not_provided(
        self,
    ):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.metadata_last_modified == "2024-10-01T17:34:56+00:00"

    @pytest.mark.parametrize(
        ("date_format", "expected_date"),
        [
            ("test-iso-8601-date.eml", "2025-07-29T12:42:06+00:00"),
            ("test-rfc2822-date.eml", "2025-07-29T12:42:06+00:00"),
        ],
    )
    def and_it_correctly_parses_various_date_formats_like_the_ones_that_occur_in_the_wild(
        self, date_format: str, expected_date: str
    ):
        ctx = EmailPartitioningContext(example_doc_path(f"eml/{date_format}"))
        assert ctx.metadata_last_modified == expected_date

    def and_it_returns_none_when_date_header_is_invalid(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/test-invalid-date.eml"))
        assert ctx._sent_date is None

    def and_it_falls_back_to_filesystem_last_modified_when_no_Date_header_is_present(
        self, get_last_modified_date_: Mock
    ):
        """Not an expected case as according to RFC 5322, the Date header is required."""
        filesystem_last_modified = "2024-07-09T14:08:17"
        get_last_modified_date_.return_value = filesystem_last_modified

        ctx = EmailPartitioningContext(example_doc_path("eml/rfc822-no-date.eml"))

        assert ctx.metadata_last_modified == filesystem_last_modified

    def and_it_returns_None_when_no_last_modified_is_available(self):
        with open(example_doc_path("eml/rfc822-no-date.eml"), "rb") as f:
            ctx = EmailPartitioningContext(file=f)
            assert ctx.metadata_last_modified is None

    # -- .msg ------------------------------------

    def it_loads_the_email_message_from_the_filesystem_when_a_path_is_provided(self):
        ctx = EmailPartitioningContext(file_path=example_doc_path("eml/simple-rfc-822.eml"))
        assert isinstance(ctx.msg, EmailMessage)

    def and_it_loads_the_email_message_from_a_file_like_object_when_one_is_provided(self):
        with open(example_doc_path("eml/simple-rfc-822.eml"), "rb") as f:
            ctx = EmailPartitioningContext(file=f)
            assert isinstance(ctx.msg, EmailMessage)

    # -- .partitioning_kwargs --------------------

    def it_passes_along_the_kwargs_it_received_on_construction(self):
        kwargs = {"foo": "bar", "baz": "qux"}
        ctx = EmailPartitioningContext(kwargs=kwargs)

        assert ctx.partitioning_kwargs == kwargs

    # -- .process_attachments --------------------

    @pytest.mark.parametrize("process_attachments", [True, False])
    def it_knows_whether_the_caller_wants_to_also_partition_attachments(
        self, process_attachments: bool
    ):
        ctx = EmailPartitioningContext(process_attachments=process_attachments)
        assert ctx.process_attachments == process_attachments

    def but_by_default_it_ignores_attachments(self):
        ctx = EmailPartitioningContext()
        assert ctx.process_attachments is False

    # -- .subject --------------------------------

    def it_provides_access_to_the_email_Subject_as_a_string(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-word-encoded-subject.eml"))
        assert ctx.subject == "Simple email with ☸☿ Unicode subject"

    def but_it_returns_None_when_there_is_no_Subject_header(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-subject.eml"))
        assert ctx.subject is None

    # -- .to_addresses ---------------------------

    def it_provides_access_to_the_To_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.to_addresses == ["Bob <bob@example.com>", "Sue <sue@example.com>"]

    def but_it_returns_None_when_there_are_no_To_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-to.eml"))
        assert ctx.to_addresses is None

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def ctx_args(self) -> dict[str, Any]:
        return {
            "file_path": None,
            "file": None,
            "content_source": "text/html",
            "metadata_file_path": None,
            "metadata_last_modified": None,
            "process_attachments": False,
            "kwargs": {},
        }

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest) -> Mock:
        return function_mock(request, "unstructured.partition.email.get_last_modified_date")


# ================================================================================================
# MODULE-LEVEL FIXTURES
# ================================================================================================


@pytest.fixture()
def nested_attached_emails() -> io.BytesIO:
    """An email with an email attached, which in turn has an email attached.

    Each attached email has `ATTACHMENT_BYTES` attached three times: sent with
    Content-Transfer-Encoding "binary", with no Content-Transfer-Encoding header (which means
    "7bit"; these bytes are not, but such parts are found in real mail) and in Base64. Built from
    bytes, since `EmailMessage` would choose its own transfer-encoding.
    """
    attachment_base64 = base64.b64encode(ATTACHMENT_BYTES)
    level_2 = (
        b"From: carol@example.com\r\n"
        b"Subject: Level 2\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-2"\r\n'
        b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the level 2 email.\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="binary-2.png"\r\n'
        b"Content-Transfer-Encoding: binary\r\n"
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="7bit-2.png"\r\n'
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="base64-2.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b"\r\n" + attachment_base64 + b"\r\n"
        b"--level-2--\r\n"
    )
    level_1 = (
        b"From: bob@example.com\r\n"
        b"Subject: Level 1\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-1"\r\n'
        b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the level 1 email.\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="binary-1.png"\r\n'
        b"Content-Transfer-Encoding: binary\r\n"
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="7bit-1.png"\r\n'
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="base64-1.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b"\r\n" + attachment_base64 + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: message/rfc822\r\n"
        b'Content-Disposition: attachment; filename="level-2.eml"\r\n'
        b"\r\n" + level_2 + b"\r\n"
        b"--level-1--\r\n"
    )
    return io.BytesIO(
        b"From: alice@example.com\r\n"
        b"Subject: Level 0\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-0"\r\n'
        b"\r\n"
        b"--level-0\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the email.\r\n"
        b"--level-0\r\n"
        b"Content-Type: message/rfc822\r\n"
        b'Content-Disposition: attachment; filename="level-1.eml"\r\n'
        b"\r\n" + level_1 + b"\r\n"
        b"--level-0--\r\n"
    )


@pytest.fixture()
def webp_attachment_email() -> io.BytesIO:
    """An email with a plain-text body and the example WEBP image attached."""
    msg = EmailMessage()
    msg.set_content("This is an email with a WEBP attachment.")
    with open(example_doc_path("img/DA-1p.webp"), "rb") as f:
        msg.add_attachment(f.read(), maintype="image", subtype="webp", filename="DA-1p.webp")
    return io.BytesIO(msg.as_bytes())
