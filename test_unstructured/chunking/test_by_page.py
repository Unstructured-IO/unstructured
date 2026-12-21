# pyright: reportPrivateUsage=false

"""Test suite for the `unstructured.chunking.by_page` module."""

from __future__ import annotations

import pytest

from unstructured.chunking import add_chunking_strategy
from unstructured.chunking.by_page import chunk_by_page, iter_chunk_by_page
from unstructured.chunking.dispatch import chunk
from unstructured.documents.elements import (
    CompositeElement,
    ElementMetadata,
    Image,
    Table,
    TableChunk,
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
    pytest.importorskip("tiktoken")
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


def test_output_chunks_carry_page_metadata():
    elements = [
        Title("Page One Title", metadata=ElementMetadata(page_number=1)),
        Text("Page one body.", metadata=ElementMetadata(page_number=1)),
        Text("Page two body.", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements)

    assert [c.metadata.page_number for c in chunks] == [1, 2]


def test_overlap_is_cleared_at_page_boundaries_but_kept_within_a_page():
    elements = [
        Text("alpha", metadata=ElementMetadata(page_number=1)),
        Text("bravo", metadata=ElementMetadata(page_number=2)),
    ]

    cross_page = chunk_by_page(elements, overlap=3, overlap_all=True)

    assert len(cross_page) == 2
    assert cross_page[0].text == "alpha"
    assert cross_page[1].text == "bravo"
    assert "pha" not in cross_page[1].text
    assert [c.metadata.page_number for c in cross_page] == [1, 2]

    same_page = chunk_by_page(
        [
            Text("alpha", metadata=ElementMetadata(page_number=1)),
            Text("bravo", metadata=ElementMetadata(page_number=1)),
        ],
        max_characters=15,
        new_after_n_chars=4,
        overlap=3,
        overlap_all=True,
    )

    assert len(same_page) == 2
    assert same_page[1].text == "pha\n\nbravo"
    assert [c.metadata.page_number for c in same_page] == [1, 1]


def test_unnumbered_continuation_chunks_retain_page_without_mutating_inputs():
    el1 = Text("aaaa", metadata=ElementMetadata(page_number=7))
    el2 = Text("bbbb")
    el3 = Text("cccc", metadata=ElementMetadata(page_number=8))

    chunks = chunk_by_page([el1, el2, el3], max_characters=4)

    assert [c.text for c in chunks] == ["aaaa", "bbbb", "cccc"]
    assert [c.metadata.page_number for c in chunks] == [7, 7, 8]
    # Input elements remain untouched
    assert el2.metadata.page_number is None


def test_isolated_and_passthrough_unnumbered_tables_keep_page_without_mutating_inputs():
    table_chunked = Table("Header\nRow")
    chunks = chunk_by_page([Text("Intro", metadata=ElementMetadata(page_number=7)), table_chunked])
    assert len(chunks) == 2
    assert isinstance(chunks[1], (Table, TableChunk))
    assert [c.metadata.page_number for c in chunks] == [7, 7]
    assert table_chunked.metadata.page_number is None

    table_passthrough = Table("Header\nRow")
    passthrough_chunks = chunk_by_page(
        [Text("Intro", metadata=ElementMetadata(page_number=7)), table_passthrough],
        skip_table_chunking=True,
    )
    assert len(passthrough_chunks) == 2
    assert passthrough_chunks[1] is not table_passthrough
    assert passthrough_chunks[1].metadata.page_number == 7
    assert table_passthrough.metadata.page_number is None


def test_zero_based_first_page_stays_separate_from_page_one():
    chunks_01 = chunk_by_page(
        [
            Text("Cover page.", metadata=ElementMetadata(page_number=0)),
            Text("First page.", metadata=ElementMetadata(page_number=1)),
        ]
    )
    assert [c.text for c in chunks_01] == ["Cover page.", "First page."]
    assert [c.metadata.page_number for c in chunks_01] == [0, 1]

    chunks_001 = chunk_by_page(
        [
            Text("Cover part A.", metadata=ElementMetadata(page_number=0)),
            Text("Cover part B.", metadata=ElementMetadata(page_number=0)),
            Text("First page.", metadata=ElementMetadata(page_number=1)),
        ]
    )
    assert len(chunks_001) == 2
    assert chunks_001[0].text == "Cover part A.\n\nCover part B."
    assert [c.metadata.page_number for c in chunks_001] == [0, 1]


@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_numbered_empty_image_updates_page_for_unnumbered_table_and_text(
    include_orig_elements: bool,
):
    img = Image("", metadata=ElementMetadata(page_number=8))
    table = Table("Header\nRow")
    continuation = Text("Unnumbered continuation.")
    elements = [
        Text("Page seven.", metadata=ElementMetadata(page_number=7)),
        img,
        table,
        continuation,
    ]

    chunks = chunk_by_page(elements, include_orig_elements=include_orig_elements)

    assert [c.text for c in chunks] == ["Page seven.", "Header\nRow", "Unnumbered continuation."]
    assert [c.metadata.page_number for c in chunks] == [7, 8, 8]
    assert table.metadata.page_number is None
    assert continuation.metadata.page_number is None


@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_numbered_empty_image_followed_directly_by_unnumbered_text(
    include_orig_elements: bool,
):
    continuation = Text("After empty image.")
    elements = [
        Text("Page seven.", metadata=ElementMetadata(page_number=7)),
        Image("", metadata=ElementMetadata(page_number=8)),
        continuation,
    ]

    chunks = chunk_by_page(elements, include_orig_elements=include_orig_elements)

    assert [c.text for c in chunks] == ["Page seven.", "After empty image."]
    assert [c.metadata.page_number for c in chunks] == [7, 8]
    assert continuation.metadata.page_number is None


def test_cleared_overlap_does_not_reduce_next_page_char_budget():
    elements = [
        Text("alpha", metadata=ElementMetadata(page_number=1)),
        Text("bravo", metadata=ElementMetadata(page_number=2)),
        Text("charlie", metadata=ElementMetadata(page_number=2)),
    ]

    chunks = chunk_by_page(elements, max_characters=15, overlap=3, overlap_all=True)

    assert [c.text for c in chunks] == ["alpha", "bravo\n\ncharlie"]
    assert [c.metadata.page_number for c in chunks] == [1, 2]


def test_cleared_overlap_does_not_reduce_next_page_token_budget():
    pytest.importorskip("tiktoken")
    elements = [
        Text("alpha gamma", metadata=ElementMetadata(page_number=1)),
        Text("one two three", metadata=ElementMetadata(page_number=2)),
        Text("four five", metadata=ElementMetadata(page_number=2)),
    ]

    # Page 2 alone is 6 tokens ("one two three\n\nfour five"); with stale overlap from page 1
    # ("gamma\n\n...") it would be 8 tokens, exceed max_tokens=6, and split unnecessarily.
    chunks = chunk_by_page(
        elements,
        max_tokens=6,
        overlap=5,
        overlap_all=True,
        tokenizer="cl100k_base",
    )

    assert [c.text for c in chunks] == ["alpha gamma", "one two three\n\nfour five"]
    assert [c.metadata.page_number for c in chunks] == [1, 2]
