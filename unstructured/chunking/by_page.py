"""Implementation of chunking by page.

Main entry point is the `@add_chunking_strategy()` decorator.
"""

from __future__ import annotations

import copy
from functools import cached_property
from typing import Iterable, Iterator, Optional

from unstructured.chunking.base import (
    BoundaryPredicate,
    ChunkingOptions,
    PreChunker,
    is_on_next_page,
)
from unstructured.documents.elements import Element


def chunk_by_page(
    elements: Iterable[Element],
    *,
    include_orig_elements: Optional[bool] = None,
    max_characters: Optional[int] = None,
    max_tokens: Optional[int] = None,
    new_after_n_chars: Optional[int] = None,
    new_after_n_tokens: Optional[int] = None,
    overlap: Optional[int] = None,
    overlap_all: Optional[bool] = None,
    tokenizer: Optional[str] = None,
    repeat_table_headers: Optional[bool] = None,
    skip_table_chunking: Optional[bool] = None,
    isolate_table: Optional[bool] = None,
    split_on_sentences: Optional[bool] = None,
) -> list[Element]:
    """Split `elements` along page boundaries.

    Each detected page change starts a new chunk, so a chunk never merges two numbered
    pages together. Because physical pages remain isolated, overlap (`overlap`, `overlap_all`)
    is retained between chunks within the same page and cleared at page boundaries.

    A single page can still produce multiple chunks when `max_characters` (or `max_tokens`),
    `new_after_n_chars` (or `new_after_n_tokens`), or `isolate_table=True` splits elements on
    that page. Elements without a page number (`page_number=None`) are best-effort assumed to
    continue the current page (and receive that known `page_number` in output metadata without
    mutating input elements, including `Table` elements passed through unchanged under
    `skip_table_chunking=True`), so unnumbered continuations cannot establish a physical page
    boundary on their own. Documents with missing or incomplete initial page metadata cannot
    establish physical page boundaries before the first numbered element.

    Text from different source documents, like an email message and each of its attachments, is
    never combined into one chunk or carried into another as overlap. Page numbers restart in each
    source document, so an unnumbered element never takes its page number from another document.

    Small pages are deliberately *not* combined: merging two pages into one chunk would
    break page isolation. There is therefore no `combine_text_under_n_chars` argument here,
    unlike `chunk_by_title`.

    Parameters
    ----------
    elements
        A list of unstructured elements. Usually the output of a partition function.
    include_orig_elements
        When `True` (default), add elements from pre-chunk to the `.metadata.orig_elements` field
        of the chunk(s) formed from that pre-chunk. Among other things, this allows access to
        original-element metadata that cannot be consolidated and is dropped in the course of
        chunking. Chunks split from an element larger than `SPLIT_ORIG_ELEMENTS_MAX_CHARS`
        (1,000,000 characters of text, HTML and image data) get no `.metadata.orig_elements`,
        since each of them would repeat the whole element.
    max_characters
        Hard maximum chunk length. No chunk will exceed this length. A single element that exceeds
        this length will be divided into two or more chunks using text-splitting. Mutually
        exclusive with `max_tokens`.
    max_tokens
        Hard maximum chunk token count. No chunk will exceed this token count. Requires `tokenizer`
        to be specified. Mutually exclusive with `max_characters`.
    new_after_n_chars
        A chunk that of this length or greater is not extended to include the next element, even if
        that element would fit without exceeding `max_characters`. A "soft max" length that can be
        used in conjunction with `max_characters` to limit most chunks to a preferred length while
        still allowing larger elements to be included in a single chunk without resorting to
        text-splitting. Defaults to `max_characters` when not specified, which effectively disables
        any soft window. Specifying 0 for this argument causes each element to appear in a chunk by
        itself (although an element with text longer than `max_characters` will be still be split
        into two or more chunks).
    new_after_n_tokens
        Token-based equivalent of `new_after_n_chars`. A chunk with this token count or greater is
        not extended. Requires `max_tokens` and `tokenizer` to be specified.
    overlap
        Specifies the length of a string ("tail") to be drawn from each chunk and prefixed to the
        next chunk as a context-preserving mechanism. By default, this only applies to split-chunks
        where an oversized element is divided into multiple chunks by text-splitting. The length is
        in characters, or in tokens when token-based chunking is configured (`max_tokens` with
        `tokenizer`).
    overlap_all
        Default: `False`. When `True`, apply overlap between "normal" chunks formed from whole
        elements and not subject to text-splitting. Use this with caution as it produces a certain
        level of "pollution" of otherwise clean semantic chunk boundaries.
    tokenizer
        The tokenizer to use for token-based chunking. Can be either an encoding name (e.g.,
        "cl100k_base") or a model name (e.g., "gpt-4"). Required when using `max_tokens`.
    repeat_table_headers
        Default: `True`. When `True`, repeated table-header behavior is enabled for chunked table
        continuations. Specify `False` to opt out and preserve legacy table-chunk behavior.
    skip_table_chunking
        Default: `False`. When `True`, `Table` elements are passed through unchanged without
        being split into `TableChunk` elements, regardless of their size.
    isolate_table
        Default: `True`. When `True`, `Table` and `TableChunk` elements are always staged in
        their own pre-chunk and never combined with adjacent non-table elements. Specify
        `False` to allow tables to share pre-chunks with adjacent elements (the pre-#4307
        behavior).
    split_on_sentences
        Default: `False`. When `True`, an element that exceeds the maximum chunk size is split at
        the end of a sentence rather than between any two words. A sentence that does not fit in a
        chunk by itself is still split between words. Does not apply to tables or code. Sentences
        are located with the same spaCy model used for partitioning.
    """
    # -- raises ValueError on invalid parameters --
    opts = _ByPageChunkingOptions.new(
        include_orig_elements=include_orig_elements,
        max_characters=max_characters,
        max_tokens=max_tokens,
        new_after_n_chars=new_after_n_chars,
        new_after_n_tokens=new_after_n_tokens,
        overlap=overlap,
        overlap_all=overlap_all,
        tokenizer=tokenizer,
        repeat_table_headers=repeat_table_headers,
        skip_table_chunking=skip_table_chunking,
        isolate_table=isolate_table,
        split_on_sentences=split_on_sentences,
    )

    return _chunk_by_page(elements, opts)


def iter_chunk_by_page(
    elements: Iterable[Element],
    *,
    include_orig_elements: Optional[bool] = None,
    max_characters: Optional[int] = None,
    max_tokens: Optional[int] = None,
    new_after_n_chars: Optional[int] = None,
    new_after_n_tokens: Optional[int] = None,
    overlap: Optional[int] = None,
    overlap_all: Optional[bool] = None,
    tokenizer: Optional[str] = None,
    repeat_table_headers: Optional[bool] = None,
    skip_table_chunking: Optional[bool] = None,
    isolate_table: Optional[bool] = None,
    split_on_sentences: Optional[bool] = None,
) -> Iterator[Element]:
    """Lazy `chunk_by_page`: yields each chunk as it is formed instead of returning a list.

    Accepts the same options and produces the same chunks in the same order; see
    `chunk_by_page` for the parameter documentation. Prefer this form when `elements` is
    itself lazy and the chunks are consumed one at a time, e.g. written straight to a file.
    The formed chunks are then never accumulated in a list, and the elements held at once are
    bounded by the pre-chunk being formed (plus the one element that closes it) rather than by
    the whole document.

    That bound covers the elements this function holds, not what each chunk carries. Under the
    default `include_orig_elements=True` a chunk keeps the elements it was formed from in
    `metadata.orig_elements`, so their `metadata.image_base64` payloads live as long as the chunk
    does -- shared with the source element for text, duplicated for a table, which is deep-copied.
    Streaming alone therefore gives little relief when those payloads are the bottleneck; pass
    `include_orig_elements=False` as well.

    Chunking has always been lazy internally; this exposes that pipeline rather than adding
    a second one. Options are still validated eagerly, when this function is called, not
    when the returned iterator is first advanced, so an invalid combination -- or an unknown
    `tokenizer`, when chunking by `max_tokens` -- raises here.
    """
    # -- raises ValueError on invalid parameters --
    opts = _ByPageChunkingOptions.new(
        include_orig_elements=include_orig_elements,
        max_characters=max_characters,
        max_tokens=max_tokens,
        new_after_n_chars=new_after_n_chars,
        new_after_n_tokens=new_after_n_tokens,
        overlap=overlap,
        overlap_all=overlap_all,
        tokenizer=tokenizer,
        repeat_table_headers=repeat_table_headers,
        skip_table_chunking=skip_table_chunking,
        isolate_table=isolate_table,
        split_on_sentences=split_on_sentences,
    )

    return _iter_chunk_by_page(elements, opts)


def _chunk_by_page(elements: Iterable[Element], opts: _ByPageChunkingOptions) -> list[Element]:
    """Implementation of actual "by-page" chunking."""
    # -- Note(scanny): it might seem like over-abstraction for this to be a separate function but
    # -- it eases overriding or adding individual chunking options when customizing a stock chunker.
    return list(_iter_chunk_by_page(elements, opts))


def _with_page_number(chunk: Element, page_number: int) -> Element:
    """Return a shallow copy of `chunk` carrying `page_number` without mutating inputs."""
    copied_chunk = copy.copy(chunk)
    copied_metadata = copy.copy(chunk.metadata)
    copied_metadata.page_number = page_number
    copied_chunk.metadata = copied_metadata
    return copied_chunk


def _iter_chunk_by_page(
    elements: Iterable[Element], opts: _ByPageChunkingOptions
) -> Iterator[Element]:
    """Lazy implementation of actual "by-page" chunking, shared with `_chunk_by_page`."""
    active_page_number: Optional[int] = None
    source_document: Optional[int] = None

    for pre_chunk in PreChunker.iter_pre_chunks(elements, opts):
        # -- an unnumbered element never takes its page number from another source document --
        if pre_chunk.source_document != source_document:
            active_page_number = None
            source_document = pre_chunk.source_document
        chunk_page = pre_chunk.last_page_number
        if chunk_page is not None:
            active_page_number = chunk_page

        for chunk in pre_chunk.iter_chunks():
            if chunk.metadata.page_number is not None:
                active_page_number = chunk.metadata.page_number
            elif active_page_number is not None:
                chunk = _with_page_number(chunk, active_page_number)
            yield chunk
        # -- release the emitted pre-chunk before advancing. The loop variable would otherwise
        # -- keep its elements alive while the next pre-chunk fills, so a streaming caller would
        # -- hold two pre-chunks' worth of elements at each transition instead of one.
        del pre_chunk


class _ByPageChunkingOptions(ChunkingOptions):
    """Options for `by_page` chunking."""

    @property
    def clear_overlap_on_semantic_boundary(self) -> bool:
        """Clear inter-chunk overlap whenever a new page begins."""
        return True

    @cached_property
    def boundary_predicates(self) -> tuple[BoundaryPredicate, ...]:
        """The semantic-boundary detectors to be applied to break pre-chunks.

        For the `by_page` strategy this is a single detector: a page boundary, i.e. an
        element whose page number differs from the page number of the preceding elements.
        """

        def iter_boundary_predicates() -> Iterator[BoundaryPredicate]:
            yield is_on_next_page()

        return tuple(iter_boundary_predicates())
