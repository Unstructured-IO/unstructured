"""A chunk never holds text from two source documents, such as an email and its attachment."""

from __future__ import annotations

import base64
import io
from typing import Any, Callable

import pytest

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
)
from unstructured.partition.email import partition_email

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


def test_chunk_by_title_combines_small_sections_of_one_document():
    """Small sections of the same document are still combined."""
    elements: list[Element] = [
        Text("Intro.", metadata=ElementMetadata(filename="a.txt")),
        Text("More intro.", metadata=ElementMetadata(filename="a.txt")),
    ]

    assert [c.text for c in chunk_by_title(elements)] == ["Intro.\n\nMore intro."]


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
