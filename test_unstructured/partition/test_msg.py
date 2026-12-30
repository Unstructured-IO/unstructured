"""Test suite for `unstructured.partition.msg` module."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from oxmsg import Message
from oxmsg.attachment import Attachment

from test_unstructured.unit_utils import (
    FixtureRequest,
    LogCaptureFixture,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
    property_mock,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import (
    DataSourceMetadata,
    ElementMetadata,
    ListItem,
    NarrativeText,
    Text,
)
from unstructured.partition.common import UnsupportedFileFormatError
from unstructured.partition.msg import MsgPartitionerOptions, _split_addresses, partition_msg
from unstructured.staging.base import elements_to_json

EXPECTED_MSG_OUTPUT = [
    NarrativeText(text="This is a test email to use for unit tests."),
    Text(text="Important points:"),
    ListItem(text="Roses are red"),
    ListItem(text="Violets are blue"),
]


def test_partition_msg_from_filename():
    filename = example_doc_path("fake-email.msg")
    elements = partition_msg(filename=filename)
    parent_id = elements[0].metadata.parent_id

    assert elements == EXPECTED_MSG_OUTPUT
    assert (
        elements[0].metadata.to_dict()
        == ElementMetadata(
            coordinates=None,
            filename=filename,
            last_modified="2023-03-28T17:00:31+00:00",
            page_number=None,
            url=None,
            sent_from=['"Matthew Robinson" <mrobinson@unstructured.io>'],
            sent_to=["mrobinson@unstructured.io"],
            subject="Test Email",
            email_message_id="CADc-_xaLB2FeVQ7mNsoX+NJb_7hAJhBKa_zet-rtgPGenj0uVw@mail.gmail.com",
            filetype="application/vnd.ms-outlook",
            parent_id=parent_id,
            languages=["eng"],
        ).to_dict()
    )


def test_partition_msg_from_filename_returns_uns_elements():
    filename = example_doc_path("fake-email.msg")
    elements = partition_msg(filename=filename)
    assert isinstance(elements[0], NarrativeText)


def test_partition_msg_from_filename_with_metadata_filename():
    filename = example_doc_path("fake-email.msg")
    elements = partition_msg(filename=filename, metadata_filename="test")
    assert all(element.metadata.filename == "test" for element in elements)


def test_partition_msg_from_filename_with_text_content():
    filename = example_doc_path("fake-email.msg")

    elements = partition_msg(filename=filename)

    assert str(elements[0]) == "This is a test email to use for unit tests."
    assert elements[0].metadata.filename == "fake-email.msg"
    assert elements[0].metadata.file_directory == example_doc_path("")


@pytest.mark.parametrize(
    "html_body",
    [
        None,
        "",
        " \n ",
        "<html><body><p> </p></body></html>",
        "<html><body>&nbsp;<br></body></html>",
    ],
)
def test_partition_msg_uses_plain_text_body_when_html_body_produces_no_elements(
    request: FixtureRequest, html_body: str | None
):
    property_mock(request, Message, "html_body", return_value=html_body)
    property_mock(request, Message, "body", return_value="The meeting moved to Tuesday.")

    elements = partition_msg(example_doc_path("fake-email.msg"))

    assert [e.text for e in elements] == ["The meeting moved to Tuesday."]
    assert elements[0].metadata.subject == "Test Email"
    assert elements[0].metadata.filetype == "application/vnd.ms-outlook"


def test_partition_msg_prefers_html_body_when_it_has_content(request: FixtureRequest):
    property_mock(request, Message, "html_body", return_value="<p>From the HTML body.</p>")
    property_mock(request, Message, "body", return_value="From the plain-text body.")

    elements = partition_msg(example_doc_path("fake-email.msg"))

    assert [e.text for e in elements] == ["From the HTML body."]


@pytest.mark.parametrize(
    "error",
    [
        UnicodeDecodeError("utf-8", b"\xa0", 0, 1, "invalid start byte"),
        LookupError("unknown encoding: windows-874"),
    ],
)
def test_partition_msg_skips_an_undecodable_plain_text_body_when_there_is_an_html_body(
    request: FixtureRequest, caplog: LogCaptureFixture, error: Exception
):
    property_mock(request, Message, "html_body", return_value="<p> </p>")
    property_mock(
        request,
        Message,
        "body",
        side_effect=error,
    )

    assert partition_msg(example_doc_path("fake-email.msg")) == []
    assert "Could not decode the plain-text body" in caplog.text

    # -- the attachments are still partitioned --
    elements = partition_msg(example_doc_path("fake-email-attachment.msg"))
    assert {e.metadata.filename for e in elements} == {"fake-attachment.txt"}


@pytest.mark.parametrize(
    "error",
    [
        UnicodeDecodeError("utf-8", b"\xa0", 0, 1, "invalid start byte"),
        LookupError("unknown encoding: windows-874"),
    ],
)
@pytest.mark.parametrize("html_body", [None, ""])
def test_partition_msg_raises_on_an_undecodable_plain_text_body_without_an_html_body(
    request: FixtureRequest, html_body: str | None, error: Exception
):
    property_mock(request, Message, "html_body", return_value=html_body)
    property_mock(
        request,
        Message,
        "body",
        side_effect=error,
    )

    with pytest.raises(type(error)):
        partition_msg(example_doc_path("fake-email.msg"))


def test_partition_msg_raises_with_missing_file():
    filename = example_doc_path("doesnt-exist.msg")
    with pytest.raises(FileNotFoundError):
        partition_msg(filename=filename)


def test_partition_msg_from_file():
    filename = example_doc_path("fake-email.msg")
    with open(filename, "rb") as f:
        elements = partition_msg(file=f)
    assert elements == EXPECTED_MSG_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


def test_partition_msg_from_file_with_metadata_filename():
    filename = example_doc_path("fake-email.msg")
    with open(filename, "rb") as f:
        elements = partition_msg(file=f, metadata_filename="test")
    assert elements == EXPECTED_MSG_OUTPUT
    for element in elements:
        assert element.metadata.filename == "test"


def test_partition_msg_uses_file_path_when_both_are_specified():
    elements = partition_msg(example_doc_path("fake-email.msg"), file=io.BytesIO(b"abcde"))
    assert elements == EXPECTED_MSG_OUTPUT


def test_partition_msg_raises_with_neither():
    with pytest.raises(ValueError):
        partition_msg()


# -- attachments ---------------------------------------------------------------------------------


def test_partition_msg_can_process_attachments():
    elements = partition_msg(
        example_doc_path("fake-email-multiple-attachments.msg"), process_attachments=True
    )

    assert all(e.metadata.filename == "fake-email-multiple-attachments.msg" for e in elements[:5])
    assert all(e.metadata.filename == "unstructured_logo.png" for e in elements[5:7])
    assert all(e.metadata.filename == "dense_doc.pdf" for e in elements[7:340])
    assert all(e.metadata.filename == "Engineering Onboarding.pptx" for e in elements[340:])
    assert [e.text for e in elements[:5]] == [
        "Here are those documents.",
        "--",
        "Mallori Harrell",
        "Unstructured Technologies",
        "Data Scientist",
    ]
    assert [type(e).__name__ for e in elements][:10] == [
        "NarrativeText",
        "Text",
        "Text",
        "Text",
        "Text",
        "Image",
        "Text",
        "Text",
        "Title",
        "Text",
    ]
    assert [type(e).__name__ for e in elements][-10:] == [
        "Title",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
        "ListItem",
    ]


@pytest.mark.parametrize("data_source_metadata", [None, DataSourceMetadata(version="2")])
def test_partition_msg_does_not_take_url_or_data_source_from_an_attachment(
    request: FixtureRequest, data_source_metadata: DataSourceMetadata | None
):
    element = NarrativeText(
        "The quick brown fox jumps over the lazy dog.",
        metadata=ElementMetadata(
            data_source=DataSourceMetadata(permissions_data=[{"read": ["everyone"]}]),
            url="https://example.com/report.pdf",
        ),
    )
    property_mock(request, Attachment, "file_name", return_value="elements.json")
    property_mock(
        request, Attachment, "file_bytes", return_value=elements_to_json([element]).encode()
    )

    elements = partition_msg(
        example_doc_path("fake-email-attachment.msg"), data_source_metadata=data_source_metadata
    )

    attached = [e for e in elements if e.metadata.filename == "elements.json"]
    assert [e.text for e in attached] == [element.text]
    assert attached[0].metadata.url is None
    assert attached[0].metadata.data_source == data_source_metadata


def test_partition_msg_silently_skips_attachments_it_cannot_partition(request: FixtureRequest):
    function_mock(
        request, "unstructured.partition.auto.partition", side_effect=UnsupportedFileFormatError()
    )

    elements = partition_msg(
        example_doc_path("fake-email-multiple-attachments.msg"), process_attachments=True
    )

    # -- no exception is raised --
    assert elements == [
        # -- the email body is partitioned --
        NarrativeText("Here are those documents."),
        Text("--"),
        Text("Mallori Harrell"),
        Text("Unstructured Technologies"),
        Text("Data Scientist"),
        # -- no elements appear for the attachment(s) --
    ]


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_msg_from_filename_gets_filename_metadata_from_file_path():
    elements = partition_msg(example_doc_path("fake-email.msg"))

    assert all(e.metadata.filename == "fake-email.msg" for e in elements)
    assert all(e.metadata.file_directory == example_doc_path("") for e in elements)


def test_partition_msg_from_file_gets_filename_metadata_None():
    with open(example_doc_path("fake-email.msg"), "rb") as f:
        elements = partition_msg(file=f)

    assert all(e.metadata.filename is None for e in elements)
    assert all(e.metadata.file_directory is None for e in elements)


def test_partition_msg_from_filename_prefers_metadata_filename():
    elements = partition_msg(example_doc_path("fake-email.msg"), metadata_filename="a/b/c.msg")

    assert all(e.metadata.filename == "c.msg" for e in elements)
    assert all(e.metadata.file_directory == "a/b" for e in elements)


def test_partition_msg_from_file_prefers_metadata_filename():
    with open(example_doc_path("fake-email.msg"), "rb") as f:
        elements = partition_msg(file=f, metadata_filename="d/e/f.msg")

    assert all(e.metadata.filename == "f.msg" for e in elements)
    assert all(e.metadata.file_directory == "d/e" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_msg_gets_the_MSG_mime_type_in_metadata_filetype():
    MSG_MIME_TYPE = "application/vnd.ms-outlook"
    elements = partition_msg(example_doc_path("fake-email.msg"))
    assert all(e.metadata.filetype == MSG_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{MSG_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_msg_pulls_last_modified_from_message_sent_date():
    elements = partition_msg(example_doc_path("fake-email.msg"))
    assert all(e.metadata.last_modified == "2023-03-28T17:00:31+00:00" for e in elements)


def test_partition_msg_from_file_path_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    elements = partition_msg(
        example_doc_path("fake-email.msg"), metadata_last_modified=metadata_last_modified
    )

    assert elements[0].metadata.last_modified == metadata_last_modified


def test_partition_msg_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    with open(example_doc_path("fake-email.msg"), "rb") as f:
        elements = partition_msg(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_partition_msg_with_json():
    elements = partition_msg(example_doc_path("fake-email.msg"))
    assert_round_trips_through_JSON(elements)


def test_partition_msg_with_pgp_encrypted_message(caplog: LogCaptureFixture):
    elements = partition_msg(example_doc_path("fake-encrypted.msg"))

    assert elements == []
    assert "WARNING" in caplog.text
    assert "Encrypted email detected" in caplog.text


def _write_msg_with_an_encrypted_boundary(tmp_path: Path) -> Path:
    """A readable `multipart/mixed` message whose boundary parameter contains "encrypted".

    The transport headers live in the MSG property stream as UTF-16LE, so swapping the
    boundary for one of the same length leaves the rest of the file untouched.
    """
    original = "0000000000005d654405f082adb7"
    boundary = "encrypted0005d654405f082adb7"
    assert len(boundary) == len(original)
    data = Path(example_doc_path("fake-email-attachment.msg")).read_bytes()
    patched = data.replace(original.encode("utf-16-le"), boundary.encode("utf-16-le"))
    assert patched != data
    msg_path = tmp_path / "encrypted-boundary.msg"
    msg_path.write_bytes(patched)
    return msg_path


def _write_msg_whose_content_type_comment_says_unencrypted(tmp_path: Path) -> Path:
    """A readable `multipart/mixed` message carrying the comment `(UNENCRYPTED)`.

    The boundary is shortened by the length of the comment so the header value keeps its
    size; nothing reads it, since the body and attachments come from the MSG streams.
    """
    original = 'multipart/mixed; boundary="0000000000005d654405f082adb7"'
    commented = 'multipart/mixed (UNENCRYPTED); boundary="654405f082adb7"'
    assert len(commented) == len(original)
    data = Path(example_doc_path("fake-email-attachment.msg")).read_bytes()
    patched = data.replace(original.encode("utf-16-le"), commented.encode("utf-16-le"))
    assert patched != data
    msg_path = tmp_path / "unencrypted-comment.msg"
    msg_path.write_bytes(patched)
    return msg_path


def test_partition_msg_reads_a_message_whose_content_type_comment_says_unencrypted(
    tmp_path: Path,
):
    msg_path = _write_msg_whose_content_type_comment_says_unencrypted(tmp_path)

    elements = partition_msg(str(msg_path), process_attachments=True)

    assert [e.text for e in elements] == [
        "Hello!",
        "Here's the attachments!",
        "It includes:",
        "Lots of whitespace",
        "Little to no content",
        "and is a quick read",
        "Best,",
        "Mallori",
        "Hey this is a fake attachment!",
    ]


def test_partition_msg_reads_a_message_whose_boundary_parameter_says_encrypted(tmp_path: Path):
    msg_path = _write_msg_with_an_encrypted_boundary(tmp_path)

    elements = partition_msg(str(msg_path), process_attachments=True)

    assert [e.text for e in elements] == [
        "Hello!",
        "Here's the attachments!",
        "It includes:",
        "Lots of whitespace",
        "Little to no content",
        "and is a quick read",
        "Best,",
        "Mallori",
        "Hey this is a fake attachment!",
    ]
    assert [e.metadata.filename for e in elements] == (
        [msg_path.name] * 8 + ["fake-attachment.txt"]
    )


@pytest.mark.parametrize(
    "content_type",
    ["multipart/mixed; x*", "text/html; charset*", "text/plain; x*=\x00''a"],
    ids=["truncated-parameter", "truncated-charset", "null-in-parameter"],
)
def test_partition_msg_reads_a_message_whose_content_type_parameter_is_malformed(
    content_type: str, request: FixtureRequest
):
    # -- a Content-Type value is the sender's to write, and the standard library's structured
    # -- header parser raises on each of these: IndexError on a parameter name cut off at its
    # -- `*`, ValueError on a NUL inside one. The encryption guard runs for every message, so
    # -- one such value failed the whole partition of a message that reads fine --
    property_mock(request, Message, "message_headers", return_value={"Content-Type": content_type})

    elements = partition_msg(example_doc_path("fake-email.msg"))

    assert [e.text for e in elements] == [
        "This is a test email to use for unit tests.",
        "Important points:",
        "Roses are red",
        "Violets are blue",
    ]


def test_add_chunking_strategy_by_title_on_partition_msg():
    filename = example_doc_path("fake-email.msg")

    elements = partition_msg(filename=filename)
    chunk_elements = partition_msg(filename, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


# -- language behaviors --------------------------------------------------------------------------


def test_partition_msg_element_metadata_has_languages():
    filename = "example-docs/fake-email.msg"
    elements = partition_msg(filename=filename)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_msg_does_not_detect_languages_of_attachments_when_detection_is_disabled():
    elements = partition_msg(
        example_doc_path("fake-email-attachment.msg"), languages=[""], process_attachments=True
    )

    assert any(e.metadata.attached_to_filename for e in elements)
    assert all(e.metadata.languages is None for e in elements)


def test_partition_msg_respects_languages_arg():
    filename = "example-docs/fake-email.msg"
    elements = partition_msg(filename=filename, languages=["deu"])
    assert all(element.metadata.languages == ["deu"] for element in elements)


def test_partition_msg_raises_TypeError_for_invalid_languages():
    with pytest.raises(TypeError):
        filename = "example-docs/fake-email.msg"
        partition_msg(filename=filename, languages="eng")


# ================================================================================================
# ISOLATED UNIT TESTS
# ================================================================================================
# These test components used by `partition_msg()` in isolation such that all edge cases can be
# exercised.
# ================================================================================================


class DescribeMsgAttachmentFilenameSanitization:
    """Unit-test suite for filename sanitization in MSG attachments (GHSA-gm8q-m8mv-jj5m)."""

    def it_sanitizes_path_traversal_attempts(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "../../../etc/passwd"
        attachment.file_bytes = b"malicious content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "passwd"

    def it_sanitizes_absolute_unix_paths(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "/etc/passwd"
        attachment.file_bytes = b"malicious content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "passwd"

    def it_sanitizes_absolute_windows_paths(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "C:\\Windows\\System32\\config\\sam"
        attachment.file_bytes = b"malicious content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "sam"

    def it_removes_null_bytes_from_filenames(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "file\x00.txt"
        attachment.file_bytes = b"content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "file.txt"
        assert "\x00" not in partitioner._attachment_file_name

    def it_handles_dot_and_dotdot_filenames(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        opts = Mock()
        opts.metadata_last_modified = None

        # Test single dot
        attachment1 = Mock()
        attachment1.file_name = "."
        attachment1.file_bytes = b"content"
        attachment1.last_modified = None
        partitioner1 = _AttachmentPartitioner(attachment1, opts)
        assert partitioner1._attachment_file_name == "unknown"

        # Test double dot
        attachment2 = Mock()
        attachment2.file_name = ".."
        attachment2.file_bytes = b"content"
        attachment2.last_modified = None
        partitioner2 = _AttachmentPartitioner(attachment2, opts)
        assert partitioner2._attachment_file_name == "unknown"

    def it_handles_missing_filename(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = None
        attachment.file_bytes = b"content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "unknown"

    def it_allows_valid_filenames_through(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "document.pdf"
        attachment.file_bytes = b"content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "document.pdf"

    def it_handles_complex_path_traversal_with_mixed_separators(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = "..\\../\\..\\etc/passwd"
        attachment.file_bytes = b"malicious content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "passwd"

    def it_handles_empty_string_filename(self, request: FixtureRequest):
        from unstructured.partition.msg import _AttachmentPartitioner

        attachment = Mock()
        attachment.file_name = ""
        attachment.file_bytes = b"content"
        attachment.last_modified = None

        opts = Mock()
        opts.metadata_last_modified = None

        partitioner = _AttachmentPartitioner(attachment, opts)

        assert partitioner._attachment_file_name == "unknown"


class DescribeMsgPartitionerOptions:
    """Unit-test suite for `unstructured.partition.msg.MsgPartitionerOptions` objects."""

    # -- .extra_msg_metadata ---------------------

    def it_provides_email_specific_metadata_to_add_to_each_element(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = example_doc_path("fake-email-with-cc-and-bcc.msg")
        opts = MsgPartitionerOptions(**opts_args)

        m = opts.extra_msg_metadata
        assert m.bcc_recipient == ["hello@unstructured.io"]
        assert m.cc_recipient == ["steve@unstructured.io"]
        assert m.email_message_id == "14DDEF33-2BA7-4CDD-A4D8-E7C5873B37F2@gmail.com"
        assert m.sent_from == ['"John" <johnjennings702@gmail.com>']
        assert m.sent_to == ["john-ctr@unstructured.io"]
        assert m.subject == "Fake email with cc and bcc recipients"

    def it_reads_the_cc_bcc_and_message_id_headers_whatever_their_case(
        self, opts_args: dict[str, Any], Message_message_headers_: Mock
    ):
        # -- Outlook writes these headers as `CC:`, `BCC:` and `Message-ID:` --
        Message_message_headers_.return_value = {
            "To": "john-ctr@unstructured.io",
            "CC": "steve@unstructured.io",
            "BCC": "hello@unstructured.io",
            "Message-ID": "<14DDEF33-2BA7-4CDD-A4D8-E7C5873B37F2@gmail.com>",
        }
        opts_args["file_path"] = example_doc_path("fake-email-with-cc-and-bcc.msg")
        opts = MsgPartitionerOptions(**opts_args)

        m = opts.extra_msg_metadata
        assert m.cc_recipient == ["steve@unstructured.io"]
        assert m.bcc_recipient == ["hello@unstructured.io"]
        assert m.email_message_id == "14DDEF33-2BA7-4CDD-A4D8-E7C5873B37F2@gmail.com"

    def it_keeps_a_comma_in_a_quoted_display_name_inside_its_address(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path("fake-email-with-quoted-comma-names.msg")
        opts = MsgPartitionerOptions(**opts_args)

        m = opts.extra_msg_metadata
        assert m.sent_from == ['"Doe, John" <john@example.com>']
        assert m.cc_recipient == [
            '"Roe, Jane" <jane@example.com>',
            '"12\\" Display Team" <displays@example.com>',
            "steve@example.com",
        ]
        assert m.bcc_recipient == ["hello@example.com", '"Poe, Ed" <ed@example.com>']

    def it_keeps_a_quote_inside_an_address_comment_from_merging_recipients(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path("fake-email-with-quote-in-comment.msg")
        opts = MsgPartitionerOptions(**opts_args)

        m = opts.extra_msg_metadata
        assert m.cc_recipient == [
            'steve@example.com (12" display team)',
            '"Roe, Jane" <jane@example.com>',
        ]
        assert m.bcc_recipient == [
            'hello@example.com (12" display team)',
            "bob@example.com (nested (a, b), c)",
        ]

    # -- .is_encrypted ---------------------------

    @pytest.mark.parametrize(
        ("file_name", "expected_value"), [("fake-encrypted.msg", True), ("fake-email.msg", False)]
    )
    def it_knows_when_the_msg_is_encrypted(
        self, file_name: str, expected_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path(file_name)
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is expected_value

    def and_it_recognizes_an_encrypted_msg_whose_header_name_is_lowercase(
        self, tmp_path: Path, opts_args: dict[str, Any]
    ):
        # -- a header name is case-insensitive, so `content-type:` names the same header as
        # -- `Content-Type:`. Missing it partitions the ciphertext into elements instead of
        # -- warning and returning nothing.
        # -- the transport headers are stored as UTF-16LE in the MSG property stream, so the
        # -- replacement keeps the file byte-for-byte the same apart from the header name --
        lowered = (
            Path(example_doc_path("fake-encrypted.msg"))
            .read_bytes()
            .replace("Content-Type".encode("utf-16-le"), "content-type".encode("utf-16-le"))
        )
        msg_path = tmp_path / "lowercase-content-type.msg"
        msg_path.write_bytes(lowered)
        opts_args["file_path"] = str(msg_path)
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is True

    def and_it_recognizes_an_encrypted_msg_whose_media_type_carries_a_comment(
        self, tmp_path: Path, opts_args: dict[str, Any]
    ):
        # -- a comment is allowed anywhere a Content-Type takes whitespace, and the slash in
        # -- `(PGP/MIME)` gives the value a second one. `Message.get_content_type()` counts
        # -- slashes on the raw text and falls back to `text/plain` when there is more than
        # -- one, which skipped the guard and partitioned the ciphertext --
        commented = (
            Path(example_doc_path("fake-encrypted.msg"))
            .read_bytes()
            .replace(
                'multipart/encrypted; protocol="application/pgp-encrypted"; boundary="foo"'.encode(
                    "utf-16-le"
                ),
                'multipart/encrypted (PGP/MIME); protocol="application/pgp"; boundary="fo"'.encode(
                    "utf-16-le"
                ),
            )
        )
        msg_path = tmp_path / "commented-content-type.msg"
        msg_path.write_bytes(commented)
        opts_args["file_path"] = str(msg_path)
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is True

    @pytest.mark.parametrize(
        "content_type",
        [
            '\r\n multipart/encrypted; protocol="application/pgp-encrypted"',
            'multipart/encrypted protocol="application/pgp-encrypted"',
            '"multipart/encrypted"; protocol="application/pgp-encrypted"',
            "multipart/encrypted/x",
            'multipart/encrypted (PGP)\r\n ; protocol="application/pgp-encrypted"',
        ],
        ids=[
            "folded-after-the-colon",
            "no-semicolon",
            "quoted-media-type",
            "trailing-text",
            "folded-before-the-semicolon",
        ],
    )
    def and_it_recognizes_an_encrypted_msg_a_strict_parser_reads_as_text_plain(
        self, content_type: str, opts_args: dict[str, Any], Message_message_headers_: Mock
    ):
        # -- each of these is a `multipart/encrypted` message that the standard library's
        # -- structured parser gives up on, returning the `text/plain` default and letting the
        # -- ciphertext through. Reading the media type at the head of the value recognizes
        # -- every one of them --
        Message_message_headers_.return_value = {"Content-Type": content_type}
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is True

    def but_not_when_only_a_content_type_comment_mentions_encryption(
        self, tmp_path: Path, opts_args: dict[str, Any]
    ):
        # -- `multipart/mixed (UNENCRYPTED)` says the message is readable, and the comment is
        # -- lowered into the value `get_content_type()` returns, where it matched --
        msg_path = _write_msg_whose_content_type_comment_says_unencrypted(tmp_path)
        opts_args["file_path"] = str(msg_path)
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is False

    def but_not_when_only_a_content_type_parameter_mentions_encryption(
        self, tmp_path: Path, opts_args: dict[str, Any]
    ):
        # -- a boundary is chosen by the sender and says nothing about the content, so
        # -- `multipart/mixed; boundary="encrypted..."` is an ordinary readable message --
        msg_path = _write_msg_with_an_encrypted_boundary(tmp_path)
        opts_args["file_path"] = str(msg_path)
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.is_encrypted is False

    # -- .metadata_file_path ---------------------

    def it_uses_the_metadata_file_path_arg_when_provided(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = "x/y/z.msg"
        opts_args["metadata_file_path"] = "a/b/c.msg"
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_file_path == "a/b/c.msg"

    def and_it_falls_back_to_the_MSG_file_path_arg_when_provided(self, opts_args: dict[str, Any]):
        file_path = example_doc_path("fake-email.msg")
        opts_args["file_path"] = file_path
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_file_path == file_path

    def but_it_returns_None_when_neither_path_is_available(self, opts_args: dict[str, Any]):
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_file_path is None

    # -- .metadata_last_modified -----------------

    def it_uses_metadata_last_modified_when_provided_by_the_caller(self, opts_args: dict[str, Any]):
        metadata_last_modified = "2024-03-05T17:02:53"
        opts_args["metadata_last_modified"] = metadata_last_modified
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_last_modified == metadata_last_modified

    def and_it_uses_the_message_Date_header_when_metadata_last_modified_is_not_provided(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_last_modified == "2023-03-28T17:00:31+00:00"

    @pytest.mark.parametrize("filesystem_last_modified", ["2024-06-03T20:12:53", None])
    def and_it_uses_the_last_modified_date_from_the_source_file_when_the_message_has_no_sent_date(
        self,
        opts_args: dict[str, Any],
        filesystem_last_modified: str | None,
        Message_sent_date_: Mock,
        _last_modified_prop_: Mock,
    ):
        Message_sent_date_.return_value = None
        _last_modified_prop_.return_value = filesystem_last_modified
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.metadata_last_modified == filesystem_last_modified

    # -- .msg ------------------------------------

    def it_loads_the_msg_document_from_a_file_path_when_provided(self, opts_args: dict[str, Any]):
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts = MsgPartitionerOptions(**opts_args)

        assert isinstance(opts.msg, Message)

    def and_it_loads_the_msg_document_from_a_file_like_object_when_provided(
        self, opts_args: dict[str, Any]
    ):
        with open(example_doc_path("fake-email.msg"), "rb") as f:
            opts_args["file"] = io.BytesIO(f.read())
        opts = MsgPartitionerOptions(**opts_args)

        assert isinstance(opts.msg, Message)

    def but_it_raises_when_neither_is_provided(self, opts_args: dict[str, Any]):
        with pytest.raises(ValueError, match="one of `file` or `filename` arguments must be prov"):
            MsgPartitionerOptions(**opts_args).msg

    # -- .partition_attachments ------------------

    @pytest.mark.parametrize("partition_attachments", [True, False])
    def it_knows_whether_attachments_should_also_be_partitioned(
        self, partition_attachments: bool, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = example_doc_path("fake-email.msg")
        opts_args["partition_attachments"] = partition_attachments
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.partition_attachments is partition_attachments

    # -- .partitioning_kwargs --------------------

    def it_provides_access_to_pass_through_kwargs_collected_by_the_partitioner_function(
        self, opts_args: dict[str, Any]
    ):
        opts_args["kwargs"] = {"foo": 42, "bar": "baz"}
        opts = MsgPartitionerOptions(**opts_args)

        assert opts.partitioning_kwargs == {"foo": 42, "bar": "baz"}

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture
    def _last_modified_prop_(self, request: FixtureRequest):
        return property_mock(request, MsgPartitionerOptions, "_last_modified")

    @pytest.fixture
    def Message_message_headers_(self, request: FixtureRequest):
        return property_mock(request, Message, "message_headers")

    @pytest.fixture
    def Message_sent_date_(self, request: FixtureRequest):
        return property_mock(request, Message, "sent_date")

    @pytest.fixture
    def opts_args(self) -> dict[str, Any]:
        """All default arguments for `MsgPartitionerOptions`.

        Individual argument values can be changed to suit each test. Makes construction of opts more
        compact for testing purposes.
        """
        return {
            "file": None,
            "file_path": None,
            "metadata_file_path": None,
            "metadata_last_modified": None,
            "partition_attachments": False,
            "kwargs": {},
        }


@pytest.mark.parametrize(
    ("addresses", "expected_value"),
    [
        ("a@example.com", ["a@example.com"]),
        ("a@example.com, b@example.com", ["a@example.com", "b@example.com"]),
        ('"Doe, John" <john@example.com>', ['"Doe, John" <john@example.com>']),
        (
            'a@example.com, "12\\" Display Team" <displays@example.com>, b@example.com',
            ["a@example.com", '"12\\" Display Team" <displays@example.com>', "b@example.com"],
        ),
        (
            '"Doe, John\\\\" <john@example.com>, b@example.com',
            ['"Doe, John\\\\" <john@example.com>', "b@example.com"],
        ),
        (
            'a@example.com, b@example.com, "Doe, John <john@example.com>, c@example.com',
            ["a@example.com", "b@example.com", '"Doe, John <john@example.com>, c@example.com'],
        ),
        (
            'a@example.com (12" display team), b@example.com',
            ['a@example.com (12" display team)', "b@example.com"],
        ),
        (
            "a@example.com (Doe, John), b@example.com",
            ["a@example.com (Doe, John)", "b@example.com"],
        ),
        (
            "a@example.com (outer (inner, one) still, comment), b@example.com",
            ["a@example.com (outer (inner, one) still, comment)", "b@example.com"],
        ),
        (
            "a@example.com (closes \\) here, still comment), b@example.com",
            ["a@example.com (closes \\) here, still comment)", "b@example.com"],
        ),
        (
            '"Doe (, John" <john@example.com>, b@example.com',
            ['"Doe (, John" <john@example.com>', "b@example.com"],
        ),
        (
            "a@example.com, b@example.com (unterminated, c@example.com",
            ["a@example.com", "b@example.com (unterminated, c@example.com"],
        ),
    ],
)
def test_split_addresses(addresses: str, expected_value: list[str]):
    assert _split_addresses(addresses) == expected_value


@pytest.mark.parametrize("address", ['"Doe, John" <john@example.com>', "john@example.com"])
def test_split_addresses_splits_a_long_list_in_one_pass(address: str):
    assert _split_addresses(", ".join([address] * 20_000)) == [address] * 20_000
