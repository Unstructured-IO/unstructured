# pyright: reportPrivateUsage=false

"""Test suite for the `unstructured.chunking.by_page` module."""

from __future__ import annotations

from unstructured.chunking import add_chunking_strategy
from unstructured.chunking.by_page import chunk_by_page, iter_chunk_by_page
from unstructured.chunking.dispatch import chunk
from unstructured.documents.elements import (
    CompositeElement,
    ElementMetadata,
    Text,
    Title,
)


def test_it_produces_one_chunk_per_page():
    elements = [
        Title("Chapter One", metadata=ElementMetadata(page_number=1)),
        Text("First page, first paragraph.", metadata=ElementMetadata(page_number=1)),
        Text("First page, second paragraph.", metadata=ElementMetadata(page_number=1)),
        Title("Chapter Two", metadata=ElementMetadata(page_number=2)),
        Text("Second page, first paragraph.", metadata=ElementMetadata(page_number=2)),
        Text("Third page, only paragraph.", metadata=ElementMetadata(page_number=3)),
    ]

    chunks = chunk_by_page(elements)

    assert len(chunks) == 3
    assert chunks[0].text == (
        "Chapter One\n\nFirst page, first paragraph.\n\nFirst page, second paragraph."
    )
    assert chunks[1].text == "Chapter Two\n\nSecond page, first paragraph."
    assert chunks[2].text == "Third page, only paragraph."
    assert all(isinstance(c, CompositeElement) for c in chunks)


def test_it_does_not_combine_small_pages():
    # -- even when two adjacent pages would easily fit in one chunk, they must stay
    # -- separate: merging them would break the one-chunk-per-page guarantee.
    elements = [
        Text("Tiny page one.", metadata=ElementMetadata(page_number=1)),
        Text("Tiny page two.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements)

    assert len(chunks) == 2
    assert chunks[0].text == "Tiny page one."
    assert chunks[1].text == "Tiny page two."


def test_it_keeps_elements_without_a_page_number_on_the_current_page():
    elements = [
        Text("Page one.", metadata=ElementMetadata(page_number=1)),
        Text("No page number here."),
        Text("Page two.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements)

    assert len(chunks) == 2
    assert chunks[0].text == "Page one.\n\nNo page number here."
    assert chunks[1].text == "Page two."


def test_it_splits_an_oversized_page_on_max_characters():
    elements = [
        Text("word " * 120, metadata=ElementMetadata(page_number=1)),
        Text("Next page.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements, max_characters=500)

    # -- the 600-character page is split; the second page is untouched --
    assert len(chunks) == 3
    assert all(len(c.text) <= 500 for c in chunks)
    assert chunks[-1].text == "Next page."


def test_it_respects_new_after_n_chars_within_a_page():
    elements = [
        Text("x" * 30, metadata=ElementMetadata(page_number=1)),
        Text("y" * 30, metadata=ElementMetadata(page_number=1)),
    ]

    chunks = chunk_by_page(elements, new_after_n_chars=25)

    assert len(chunks) == 2
    assert chunks[0].text == "x" * 30
    assert chunks[1].text == "y" * 30


def test_it_supports_max_tokens_within_a_page():
    elements = [
        Text("word " * 50, metadata=ElementMetadata(page_number=1)),
        Text("Next page.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements, max_tokens=20, tokenizer="cl100k_base")

    # -- the 50-token page is split; the second page is untouched --
    assert len(chunks) >= 3
    assert chunks[-1].text == "Next page."


def test_it_is_available_as_the_by_page_chunking_strategy():
    elements = [
        Text("Page one.", metadata=ElementMetadata(page_number=1)),
        Text("Page two.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk(elements, "by_page")

    assert len(chunks) == 2
    assert chunks[0].text == "Page one."
    assert chunks[1].text == "Page two."


def test_it_dispatches_from_a_partitioner_decorated_with_add_chunking_strategy():
    decorated_partitioner = add_chunking_strategy(partition_this)

    chunks = decorated_partitioner(chunking_strategy="by_page")

    assert len(chunks) == 2
    assert chunks[0].text == "Page one."
    assert chunks[1].text == "Page two."


def test_iter_chunk_by_page_yields_the_same_chunks():
    elements = [
        Title("Chapter One", metadata=ElementMetadata(page_number=1)),
        Text("First page.", metadata=ElementMetadata(page_number=1)),
        Text("Second page.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = list(iter_chunk_by_page(elements))

    assert chunks == chunk_by_page(elements)
    assert len(chunks) == 2


def partition_this(chunking_strategy=None, **kwargs):
    """Fake partitioner, for dispatch tests only."""
    return [
        Text("Page one.", metadata=ElementMetadata(page_number=1)),
        Text("Page two.", metadata=ElementMetadata(page_number=2)),
    ]
