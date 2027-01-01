"""A chunk never holds text from two source documents, such as an email and its attachment."""

from __future__ import annotations

import base64
import io
from email.message import EmailMessage
from typing import Any, Callable

import pytest

from test_unstructured.unit_utils import example_doc_path
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.by_page import chunk_by_page
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import (
    Element,
    ElementMetadata,
    Image,
    NarrativeText,
    PageBreak,
    Text,
    Title,
)
from unstructured.partition.common.metadata import (
    attachment_identity,
    is_attachment_element,
    mark_as_attachment_element,
    new_attachment_id,
)
from unstructured.partition.email import partition_email
from unstructured.partition.msg import partition_msg
from unstructured.staging.base import elements_from_dicts, elements_to_dicts

CHUNKERS: list[Callable[..., list[Element]]] = [chunk_elements, chunk_by_title, chunk_by_page]


def _email_with_text_attachment() -> bytes:
    attachment = base64.b64encode(b"Salary figures for the whole team.").decode()
    return (
        "From: alice@example.com\r\n"
        "To: bob@example.com\r\n"
        "Subject: Figures\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B"\r\n'
        "\r\n"
        "--B\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Hi Bob, please see the attachment for details.\r\n"
        "--B\r\n"
        "Content-Type: text/plain\r\n"
        'Content-Disposition: attachment; filename="salaries.txt"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        f"{attachment}\r\n"
        "--B--\r\n"
    ).encode()


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_chunking_keeps_an_email_attachment_out_of_the_message_chunk(
    chunker: Callable[..., list[Element]],
):
    elements = partition_email(
        file=io.BytesIO(_email_with_text_attachment()), metadata_filename="message.eml"
    )

    chunks = chunker(elements)

    assert [
        (c.text, c.metadata.filename, c.metadata.attached_to_filename, c.metadata.sent_to)
        for c in chunks
    ] == [
        (
            "Hi Bob, please see the attachment for details.",
            "message.eml",
            None,
            ["bob@example.com"],
        ),
        ("Salary figures for the whole team.", "salaries.txt", "message.eml", None),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_chunking_after_partitioning_matches_chunking_during_partitioning(
    chunker: Callable[..., list[Element]],
):
    strategy = {chunk_elements: "basic", chunk_by_title: "by_title", chunk_by_page: "by_page"}
    during = partition_email(
        file=io.BytesIO(_email_with_text_attachment()),
        metadata_filename="message.eml",
        chunking_strategy=strategy[chunker],
    )
    after = chunker(
        partition_email(
            file=io.BytesIO(_email_with_text_attachment()), metadata_filename="message.eml"
        )
    )

    assert [(c.text, c.metadata.filename) for c in after] == [
        (c.text, c.metadata.filename) for c in during
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize(
    "second_metadata",
    [
        {"filename": "b.txt"},
        {"filename": "a.txt", "file_directory": "/other"},
        {"filename": "a.txt", "attached_to_filename": "a.txt"},
    ],
)
def test_chunking_starts_a_new_chunk_for_each_source_document(
    chunker: Callable[..., list[Element]], second_metadata: dict[str, Any]
):
    elements: list[Element] = [
        Text("First document.", metadata=ElementMetadata(filename="a.txt", file_directory="/d")),
        Text("Still first.", metadata=ElementMetadata(filename="a.txt", file_directory="/d")),
        Text(
            "Second document.",
            metadata=ElementMetadata(**{"file_directory": "/d", **second_metadata}),
        ),
    ]

    chunks = chunker(elements)

    assert [c.text for c in chunks] == ["First document.\n\nStill first.", "Second document."]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_chunking_carries_no_overlap_into_the_next_source_document(
    chunker: Callable[..., list[Element]],
):
    elements: list[Element] = [
        NarrativeText("Body of the message.", metadata=ElementMetadata(filename="m.eml")),
        NarrativeText(
            "Attachment text.",
            metadata=ElementMetadata(filename="att.txt", attached_to_filename="m.eml"),
        ),
    ]

    chunks = chunker(elements, max_characters=30, overlap=10, overlap_all=True)

    assert [c.text for c in chunks] == ["Body of the message.", "Attachment text."]


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunking_carries_no_textless_time_bounds_into_the_next_source_document(
    chunker: Callable[..., list[Element]], include_orig_elements: bool
):
    """The time bounds of a textless element that ends a document stay out of the next one."""
    elements: list[Element] = [
        Text(
            "First document.",
            metadata=ElementMetadata(
                filename="a.wav", segment_start_seconds=0.0, segment_end_seconds=5.0
            ),
        ),
        Image(
            "",
            metadata=ElementMetadata(
                filename="a.wav", segment_start_seconds=10.0, segment_end_seconds=20.0
            ),
        ),
        Text(
            "Second document.",
            metadata=ElementMetadata(
                filename="b.wav", segment_start_seconds=60.0, segment_end_seconds=70.0
            ),
        ),
    ]

    chunks = chunker(elements, new_after_n_chars=10, include_orig_elements=include_orig_elements)

    assert [
        (c.text, c.metadata.segment_start_seconds, c.metadata.segment_end_seconds) for c in chunks
    ] == [("First document.", 0.0, 5.0), ("Second document.", 60.0, 70.0)]


def _paged_report() -> list[Element]:
    """A 3-page document, one paragraph on each page."""
    return [
        NarrativeText(
            f"Report page {n}.", metadata=ElementMetadata(filename="r.pdf", page_number=n)
        )
        for n in (1, 2, 3)
    ]


def test_chunk_by_page_gives_no_page_number_from_another_source_document():
    """An unnumbered attachment after a 3-page PDF is not labelled page 3."""
    attachment = NarrativeText(
        "Attachment text.", metadata=ElementMetadata(filename="a.txt", attached_to_filename="m.eml")
    )

    chunks = chunk_by_page([*_paged_report(), attachment])

    assert [(c.text, c.metadata.page_number) for c in chunks] == [
        ("Report page 1.", 1),
        ("Report page 2.", 2),
        ("Report page 3.", 3),
        ("Attachment text.", None),
    ]


@pytest.mark.parametrize(
    ("chunker", "kwargs"),
    [(chunk_by_page, {}), (chunk_by_title, {"multipage_sections": False})],
)
def test_page_tracking_restarts_in_each_source_document(
    chunker: Callable[..., list[Element]], kwargs: dict[str, Any]
):
    """A document that starts unnumbered and then reaches page 1 is chunked as it is on its own."""
    notes: list[Element] = [
        NarrativeText("Notes start.", metadata=ElementMetadata(filename="n.docx")),
        Title("Notes section", metadata=ElementMetadata(filename="n.docx", page_number=1)),
        NarrativeText("Notes text.", metadata=ElementMetadata(filename="n.docx", page_number=1)),
    ]

    chunks = chunker([*_paged_report(), *notes], **kwargs)

    assert [c.text for c in chunker(notes, **kwargs)] == [
        "Notes start.\n\nNotes section\n\nNotes text."
    ]
    assert [c.text for c in chunks] == [
        "Report page 1.",
        "Report page 2.",
        "Report page 3.",
        "Notes start.\n\nNotes section\n\nNotes text.",
    ]


def test_chunk_by_title_combines_small_sections_of_one_document():
    """Small sections of the same document are still combined."""
    elements: list[Element] = [
        Title("Intro", metadata=ElementMetadata(filename="a.txt")),
        Text("First section.", metadata=ElementMetadata(filename="a.txt")),
        Title("More", metadata=ElementMetadata(filename="a.txt")),
        Text("Second section.", metadata=ElementMetadata(filename="a.txt")),
    ]

    assert [c.text for c in chunk_by_title(elements)] == [
        "Intro\n\nFirst section.\n\nMore\n\nSecond section."
    ]


def test_mark_as_attachment_element_uses_one_fallback_id_when_none_is_given():
    first, second = Text("One."), Text("Two.")

    mark_as_attachment_element(first)
    mark_as_attachment_element(second)

    assert is_attachment_element(first)
    assert is_attachment_element(second)
    # -- elements of one attachment marked one at a time stay one document --
    assert attachment_identity(first) == attachment_identity(second)
    assert attachment_identity(first) != new_attachment_id()


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
def test_page_break_with_partial_file_metadata_does_not_split_a_document(
    chunker: Callable[..., list[Element]],
):
    # -- `partition(filename=<path>, metadata_filename=<bare name>, include_page_breaks=True)`
    # -- gives text with the real `file_directory` and page breaks with none --
    elements: list[Element] = [
        Text("Page one.", metadata=ElementMetadata(filename="a.pdf", file_directory="/tmp")),
        PageBreak("", metadata=ElementMetadata(filename="a.pdf")),
        Text("Page two.", metadata=ElementMetadata(filename="a.pdf", file_directory="/tmp")),
    ]

    assert [c.text for c in chunker(elements)] == ["Page one.\n\nPage two."]


def test_chunk_by_title_keeps_documents_apart_after_empty_images_without_orig_elements():
    elements: list[Element] = [
        Text("Body.", metadata=ElementMetadata(filename="m.eml")),
        Image("", metadata=ElementMetadata(filename="m.eml")),
        Text(
            "Attachment.", metadata=ElementMetadata(filename="a.txt", attached_to_filename="m.eml")
        ),
    ]

    chunks = chunk_by_title(elements, include_orig_elements=False)

    assert [(c.text, c.metadata.filename) for c in chunks] == [
        ("Body.", "m.eml"),
        ("Attachment.", "a.txt"),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_an_element_without_file_metadata_continues_the_current_document(
    chunker: Callable[..., list[Element]],
):
    """A `PageBreak` gets its filename only after chunking during partitioning."""
    elements: list[Element] = [
        Text("Before the break.", metadata=ElementMetadata(filename="a.docx")),
        PageBreak(""),
        Text("After the break.", metadata=ElementMetadata(filename="a.docx")),
    ]

    chunks = chunker(elements)

    assert [c.text for c in chunks] == ["Before the break.\n\nAfter the break."]


def _email_with_attachments(
    *attachments: tuple[str | None, str],
    subject: str = "Figures",
    body: str = "Hi Bob, please see the attachments.",
) -> bytes:
    """MIME message with a plain-text body and an attachment per (filename, text) pair.

    A named attachment is a text file. An unnamed one is a forwarded message holding the text, a
    `message/rfc822` part, whose type is known without a file-name or libmagic.
    """
    parts = [
        "From: alice@example.com\r\n"
        "To: bob@example.com\r\n"
        f"Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B"\r\n'
        "\r\n"
        "--B\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        f"{body}\r\n"
    ]
    for filename, text in attachments:
        if filename:
            parts.append(
                "--B\r\n"
                "Content-Type: text/plain\r\n"
                f'Content-Disposition: attachment; filename="{filename}"\r\n'
                "Content-Transfer-Encoding: base64\r\n"
                "\r\n"
                f"{base64.b64encode(text.encode()).decode()}\r\n"
            )
        else:
            parts.append(
                "--B\r\n"
                "Content-Type: message/rfc822\r\n"
                "Content-Disposition: attachment\r\n"
                "\r\n"
                "From: carol@example.com\r\n"
                "Subject: Forwarded\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                "\r\n"
                f"{text}\r\n"
            )
    parts.append("--B--\r\n")
    return "".join(parts).encode()


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_chunking_keeps_an_attachment_apart_from_an_email_read_without_a_filename(
    chunker: Callable[..., list[Element]],
):
    """The message body has no `filename` when the email is a file object without a name."""
    elements = partition_email(
        file=io.BytesIO(_email_with_attachments(("salaries.txt", "Salary figures.")))
    )

    chunks = chunker(elements)

    assert [(c.text, c.metadata.filename, c.metadata.sent_to) for c in chunks] == [
        ("Hi Bob, please see the attachments.", None, ["bob@example.com"]),
        ("Salary figures.", "salaries.txt", None),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_chunking_keeps_an_attachment_apart_from_a_msg_read_without_a_filename(
    chunker: Callable[..., list[Element]],
):
    with open(example_doc_path("fake-email-attachment.msg"), "rb") as f:
        elements = partition_msg(file=f)

    chunks = chunker(elements)

    assert [(c.metadata.filename, c.text.startswith("Hello!")) for c in chunks] == [
        (None, True),
        ("fake-attachment.txt", False),
    ]
    assert chunks[-1].text == "Hey this is a fake attachment!"


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize("metadata_filename", ["message.eml", None])
@pytest.mark.parametrize("attachment_names", [("invoice.txt", "invoice.txt"), (None, None)])
def test_chunking_keeps_attachments_with_the_same_name_apart(
    chunker: Callable[..., list[Element]],
    metadata_filename: str | None,
    attachment_names: tuple[str | None, str | None],
):
    first_name, second_name = attachment_names
    elements = partition_email(
        file=io.BytesIO(
            _email_with_attachments(
                (first_name, "First invoice."), (second_name, "Second invoice.")
            )
        ),
        metadata_filename=metadata_filename,
    )

    chunks = chunker(elements, max_characters=200, overlap=10, overlap_all=True)

    assert [c.text for c in chunks] == [
        "Hi Bob, please see the attachments.",
        "First invoice.",
        "Second invoice.",
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_a_leading_page_break_without_metadata_does_not_form_a_document(
    chunker: Callable[..., list[Element]],
):
    elements: list[Element] = [
        PageBreak(""),
        Text("First.", metadata=ElementMetadata(filename="a.docx")),
        Text("Second.", metadata=ElementMetadata(filename="a.docx")),
    ]

    assert [c.text for c in chunker(elements)] == ["First.\n\nSecond."]


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize("metadata_filename", [None, "message.eml"])
def test_chunking_keeps_email_bodies_apart_by_message_id(
    chunker: Callable[..., list[Element]], metadata_filename: str | None
):
    """A shared filename or subject does not mean two emails came from the same sender."""

    def body(sender: str, text: str, message_id: str | None) -> list[Element]:
        message = EmailMessage()
        message["From"] = sender
        message["Subject"] = "Proposal"
        if message_id:
            message["Message-ID"] = f"<{message_id}>"
        message.set_content(text)
        return partition_email(
            file=io.BytesIO(message.as_bytes()), metadata_filename=metadata_filename
        )

    first = "I support the proposal.\n\nPlease record my vote."
    elements = (
        body("ann@example.com", first, "one@example.com")
        + body("lee@example.com", "I oppose the proposal.", "two@example.com")
        + body("sam@example.com", "I need more time.", None)
    )

    chunks = chunker(elements, overlap=10, overlap_all=True)

    assert [(c.text, c.metadata.email_message_id, c.metadata.sent_from) for c in chunks] == [
        (first, "one@example.com", ["ann@example.com"]),
        ("I oppose the proposal.", "two@example.com", ["lee@example.com"]),
        ("I need more time.", None, ["sam@example.com"]),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize("attachment_name", ["salaries.txt", None])
def test_chunking_keeps_two_concatenated_messages_read_without_a_filename_apart(
    chunker: Callable[..., list[Element]], attachment_name: str | None
):
    """The second message's body has nothing to identify it, but it is not part of an attachment."""
    first = partition_email(
        file=io.BytesIO(_email_with_attachments((attachment_name, "Salary figures.")))
    )
    second = partition_email(
        file=io.BytesIO(
            _email_with_attachments(
                (attachment_name, "Holiday dates."), subject="Plans", body="Hi Bob, the plans."
            )
        )
    )

    chunks = chunker(first + second)

    assert [(c.text, c.metadata.subject) for c in chunks] == [
        ("Hi Bob, please see the attachments.", "Figures"),
        ("Salary figures.", None if attachment_name else "Forwarded"),
        ("Hi Bob, the plans.", "Plans"),
        ("Holiday dates.", None if attachment_name else "Forwarded"),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
@pytest.mark.parametrize("metadata_filename", ["outer.eml", None])
@pytest.mark.parametrize("inner_filename", ["inner.eml", None])
def test_chunking_keeps_the_attachment_of_an_attached_message_apart(
    chunker: Callable[..., list[Element]],
    metadata_filename: str | None,
    inner_filename: str | None,
):
    def message(subject: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = "alice@example.com"
        msg["To"] = "bob@example.com"
        msg["Subject"] = subject
        msg.set_content(body)
        return msg

    inner = message("Inner", "The inner message body.")
    inner.add_attachment("The attachment of the inner message.", filename="leaf.txt")
    outer = message("Outer", "The outer message body.")
    outer.add_attachment(inner, filename=inner_filename)
    outer.add_attachment("The attachment of the outer message.", filename="direct.txt")
    elements = partition_email(
        file=io.BytesIO(outer.as_bytes()), metadata_filename=metadata_filename
    )

    chunks = chunker(elements, max_characters=200, overlap=10, overlap_all=True)

    assert [(c.text, c.metadata.filename) for c in chunks] == [
        ("The outer message body.", metadata_filename),
        ("The inner message body.", inner_filename),
        ("The attachment of the inner message.", "leaf.txt"),
        ("The attachment of the outer message.", "direct.txt"),
    ]


@pytest.mark.parametrize("chunker", CHUNKERS)
def test_attachment_names_identify_attachments_after_a_serialization_round_trip(
    chunker: Callable[..., list[Element]],
):
    """The transient attachment-id is not serialized; file-names still keep documents apart.

    Two attachments of one message with the same file-name, or without one, cannot be told apart
    after the round trip; that limitation is documented on `_source_document()`.
    """
    elements = partition_email(
        file=io.BytesIO(
            _email_with_attachments(("first.txt", "First invoice."), ("second.txt", "Second."))
        ),
        metadata_filename="message.eml",
    )

    chunks = chunker(elements_from_dicts(elements_to_dicts(elements)))

    assert [(c.text, c.metadata.filename) for c in chunks] == [
        ("Hi Bob, please see the attachments.", "message.eml"),
        ("First invoice.", "first.txt"),
        ("Second.", "second.txt"),
    ]
