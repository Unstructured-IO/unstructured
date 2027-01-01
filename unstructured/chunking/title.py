"""Implementation of chunking by title.

Main entry point is the `@add_chunking_strategy()` decorator.
"""

from __future__ import annotations

from copy import copy
from functools import cached_property
from itertools import groupby
from typing import Callable, Iterable, Iterator, Optional

from unstructured.chunking.base import (
    BoundaryPredicate,
    ChunkingOptions,
    PreChunk,
    PreChunkCombiner,
    PreChunker,
    _iter_pre_chunk_outputs,
    is_in_next_source_document,
    is_on_next_page,
    is_title,
)
from unstructured.documents.elements import (
    TYPE_TO_TEXT_ELEMENT_MAP,
    CheckBox,
    Element,
    Table,
    TableChunk,
)

SECTION_TITLE_MAX_CHARS: int = 200
"""Longest `.metadata.section_title`; a longer title is cut because every chunk repeats it."""


def chunk_by_title(
    elements: Iterable[Element],
    *,
    combine_text_under_n_chars: Optional[int] = None,
    include_orig_elements: Optional[bool] = None,
    include_section_title: Optional[bool] = None,
    max_characters: Optional[int] = None,
    max_tokens: Optional[int] = None,
    multipage_sections: Optional[bool] = None,
    new_after_n_chars: Optional[int] = None,
    new_after_n_tokens: Optional[int] = None,
    overlap: Optional[int] = None,
    overlap_all: Optional[bool] = None,
    tokenizer: Optional[str] = None,
    repeat_table_headers: Optional[bool] = None,
    skip_element_types: Optional[list[str]] = None,
    skip_table_chunking: Optional[bool] = None,
    isolate_table: Optional[bool] = None,
    split_on_sentences: Optional[bool] = None,
) -> list[Element]:
    """Uses title elements to identify sections within the document for chunking.

    Splits off into a new CompositeElement when a title is detected or if metadata changes, which
    happens when page numbers or sections change. Cuts off sections once they have exceeded a
    character length of max_characters (or token count of max_tokens).

    Text from different source documents, like an email message and each of its attachments, is
    never combined into one chunk or carried into another as overlap.

    Parameters
    ----------
    elements
        A list of unstructured elements. Usually the output of a partition function.
    combine_text_under_n_chars
        Combines elements (for example a series of titles) until a section reaches a length of
        n characters. Defaults to `max_characters` which combines chunks whenever space allows.
        Specifying 0 for this argument suppresses combining of small chunks. Note this value is
        "capped" at the `new_after_n_chars` value since a value higher than that would not change
        this parameter's effect.
    include_orig_elements
        When `True` (default), add elements from pre-chunk to the `.metadata.orig_elements` field
        of the chunk(s) formed from that pre-chunk. Among other things, this allows access to
        original-element metadata that cannot be consolidated and is dropped in the course of
        chunking. Chunks split from an element larger than `SPLIT_ORIG_ELEMENTS_MAX_CHARS`
        (1,000,000 characters of text, HTML and image data) get no `.metadata.orig_elements`,
        since each of them would repeat the whole element.
    include_section_title
        Default: `False`. When `True`, set `.metadata.section_title` of each chunk to the text of
        the `Title` element it falls under, including the second and later chunks of a section,
        which do not contain that title. A chunk that combines several sections gets the title of
        the first one; the others are in its text. The field is not set on a chunk that starts
        before the first title of its source document. Only the first 200 characters of a longer
        title are recorded. Chunk text and size do not change.
    max_characters
        Chunks elements text and text_as_html (if present) into chunks of length
        n characters (hard max). Mutually exclusive with `max_tokens`.
    max_tokens
        Chunks elements into chunks of n tokens (hard max). Requires `tokenizer` to be specified.
        Mutually exclusive with `max_characters`.
    multipage_sections
        If True, sections can span multiple pages. Defaults to True. If False, a chunk never
        contains elements from two different pages, including when small sections are combined.
        Each unsplit text chunk then gets a bounding box if all its text elements have
        coordinates in the same system on the same source page. The box can enclose unrelated
        text on multi-column pages. Chunks with overlap from an earlier chunk have no box.
    new_after_n_chars
        Cuts off new sections once they reach a length of n characters (soft max). Defaults to
        `max_characters` when not specified, which effectively disables any soft window.
        Specifying 0 for this argument causes each element to appear in a chunk by itself (although
        an element with text longer than `max_characters` will be still be split into two or more
        chunks).
    new_after_n_tokens
        Token-based equivalent of `new_after_n_chars`. Cuts off new sections once they reach
        n tokens (soft max). Requires `max_tokens` and `tokenizer` to be specified.
    overlap
        Specifies the length of a string ("tail") to be drawn from each chunk and prefixed to the
        next chunk as a context-preserving mechanism. By default, this only applies to split-chunks
        where an oversized element is divided into multiple chunks by text-splitting. The length is
        in characters, or in tokens when token-based chunking is configured (`max_tokens` with
        `tokenizer`).
    overlap_all
        Default: `False`. When `True`, apply overlap between "normal" chunks formed from whole
        elements and not subject to text-splitting. Use this with caution as it entails a certain
        level of "pollution" of otherwise clean semantic chunk boundaries.
    tokenizer
        The tokenizer to use for token-based chunking. Can be either an encoding name (e.g.,
        "cl100k_base") or a model name (e.g., "gpt-4"). Required when using `max_tokens`.
    repeat_table_headers
        Default: `True`. When `True`, repeated table-header behavior is enabled for chunked table
        continuations. Specify `False` to opt out and preserve legacy table-chunk behavior.
    skip_element_types
        Keep selected elements separate and in order, even when they exceed the chunk size.
        Use case-sensitive element categories (e.g. `"Table"`, `"UncategorizedText"`), or
        `"CheckBox"`. Only `"Figure"` and `"Picture"` are aliases, both for `"Image"`.
        Invalid names raise `ValueError`. By default no types are skipped.

        Text on either side is chunked independently, without overlap across skipped elements.
        A passed-through element keeps its `parent_id` only if that parent was passed through
        earlier. With `include_orig_elements=True`, elements that produce no chunk also pass
        through in order. These can include images next to tables, empty tables and page breaks
        with no text. With `include_orig_elements=False`, select `"Image"` explicitly to keep
        textless images.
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
    opts = _ByTitleChunkingOptions.new(
        combine_text_under_n_chars=combine_text_under_n_chars,
        include_orig_elements=include_orig_elements,
        include_section_title=include_section_title,
        max_characters=max_characters,
        max_tokens=max_tokens,
        multipage_sections=multipage_sections,
        new_after_n_chars=new_after_n_chars,
        new_after_n_tokens=new_after_n_tokens,
        overlap=overlap,
        overlap_all=overlap_all,
        tokenizer=tokenizer,
        repeat_table_headers=repeat_table_headers,
        skip_element_types=skip_element_types,
        skip_table_chunking=skip_table_chunking,
        isolate_table=isolate_table,
        split_on_sentences=split_on_sentences,
    )
    return _chunk_by_title(elements, opts)


def iter_chunks_by_title(
    elements: Iterable[Element],
    *,
    combine_text_under_n_chars: Optional[int] = None,
    include_orig_elements: Optional[bool] = None,
    include_section_title: Optional[bool] = None,
    max_characters: Optional[int] = None,
    max_tokens: Optional[int] = None,
    multipage_sections: Optional[bool] = None,
    new_after_n_chars: Optional[int] = None,
    new_after_n_tokens: Optional[int] = None,
    overlap: Optional[int] = None,
    overlap_all: Optional[bool] = None,
    tokenizer: Optional[str] = None,
    repeat_table_headers: Optional[bool] = None,
    skip_element_types: Optional[list[str]] = None,
    skip_table_chunking: Optional[bool] = None,
    isolate_table: Optional[bool] = None,
    split_on_sentences: Optional[bool] = None,
) -> Iterator[Element]:
    """Lazy `chunk_by_title`: yields each chunk as it is formed instead of returning a list.

    Accepts the same options and produces the same chunks in the same order; see
    `chunk_by_title` for the parameter documentation. Prefer this form when `elements` is
    itself lazy and the chunks are consumed one at a time, e.g. written straight to a file.
    The formed chunks are then never accumulated in a list.

    The bound on elements held at once is looser here than in `iter_chunk_elements()`. This
    strategy recombines undersized pre-chunks, and it cannot know a pre-chunk is finished until
    it has read the following one and found it does not fit, so it holds about two pre-chunks
    rather than one. When the whole document fits in one or two chunking windows that lookahead
    reaches the end of `elements`, meaning the first chunk costs the entire source; this is
    inherent to combining and is not avoided by `combine_text_under_n_chars=0`.

    Whatever that bound, it covers the elements this function holds, not what each chunk carries.
    Under the default `include_orig_elements=True` a chunk keeps the elements it was formed from
    in `metadata.orig_elements`, so their `metadata.image_base64` payloads live as long as the
    chunk does -- shared with the source element for text, duplicated for a table, which is
    deep-copied. Streaming alone therefore gives little relief when those payloads are the
    bottleneck; pass `include_orig_elements=False` as well.

    Chunking has always been lazy internally; this exposes that pipeline rather than adding
    a second one. Options are still validated eagerly, when this function is called, not
    when the returned iterator is first advanced, so an invalid combination -- or an unknown
    `tokenizer`, when chunking by `max_tokens` -- raises here.
    """
    opts = _ByTitleChunkingOptions.new(
        combine_text_under_n_chars=combine_text_under_n_chars,
        include_orig_elements=include_orig_elements,
        include_section_title=include_section_title,
        max_characters=max_characters,
        max_tokens=max_tokens,
        multipage_sections=multipage_sections,
        new_after_n_chars=new_after_n_chars,
        new_after_n_tokens=new_after_n_tokens,
        overlap=overlap,
        overlap_all=overlap_all,
        tokenizer=tokenizer,
        repeat_table_headers=repeat_table_headers,
        skip_element_types=skip_element_types,
        skip_table_chunking=skip_table_chunking,
        isolate_table=isolate_table,
        split_on_sentences=split_on_sentences,
    )
    return _iter_chunks_by_title(elements, opts)


def _chunk_by_title(elements: Iterable[Element], opts: _ByTitleChunkingOptions) -> list[Element]:
    """Implementation of actual "by-title" chunking."""
    # -- Note(scanny): it might seem like over-abstraction for this to be a separate function but
    # -- it eases overriding or adding individual chunking options when customizing a stock chunker.
    return list(_iter_chunks_by_title(elements, opts))


def _iter_chunks_by_title(
    elements: Iterable[Element], opts: _ByTitleChunkingOptions
) -> Iterator[Element]:
    """Lazy implementation of actual "by-title" chunking, shared with `_chunk_by_title`."""
    section_titles = _SectionTitleTracker() if opts.include_section_title else None
    skip_types = opts.skip_element_types
    if not skip_types:
        yield from _iter_section_chunks(elements, opts, section_titles)
        return

    def should_skip(element: Element) -> bool:
        """Match the serialized type, including checkboxes which lack a distinct category."""
        category = "CheckBox" if isinstance(element, CheckBox) else element.category
        return category in skip_types or (opts.skip_table_chunking and isinstance(element, Table))

    # -- Keep only IDs, not the passed-through elements or their image payloads.
    passed_ids: set[str] = set()

    def pass_through(element: Element) -> Element:
        """Keep an original element, clearing any stale parent link on a copy."""
        element_id = element.id
        parent_id = element.metadata.parent_id
        if parent_id is not None and parent_id not in passed_ids:
            element = copy(element)
            element.metadata = copy(element.metadata)
            element.metadata.parent_id = None
        passed_ids.add(element_id)
        return element

    on_empty = pass_through if opts.include_orig_elements else None
    for skip, group in groupby(elements, key=should_skip):
        if not skip:
            yield from _iter_section_chunks(group, opts, section_titles, on_empty=on_empty)
            continue

        for element in group:
            element = pass_through(element)
            if section_titles is not None:
                element = _with_section_title(element, section_titles.advance([element]))
            yield element
            del element


def _iter_section_chunks(
    elements: Iterable[Element],
    opts: _ByTitleChunkingOptions,
    section_titles: Optional[_SectionTitleTracker],
    *,
    on_empty: Callable[[Element], Element] | None = None,
) -> Iterator[Element]:
    """Chunk one uninterrupted run so combining and overlap cannot cross a skipped element."""
    pre_chunks = PreChunkCombiner(
        PreChunker.iter_pre_chunks(elements, opts), opts=opts
    ).iter_combined_pre_chunks()

    if section_titles is None:
        yield from _iter_pre_chunk_outputs(pre_chunks, on_empty=on_empty)
        return

    section_title: Optional[str] = None

    def iter_tracked_pre_chunks() -> Iterator[PreChunk]:
        """Update `section_title` as each pre-chunk is taken, just before its chunks are formed."""
        nonlocal section_title
        for pre_chunk in pre_chunks:
            section_title = section_titles.advance(pre_chunk.elements)
            yield pre_chunk
            # -- release the source elements before the next pre-chunk is filled --
            del pre_chunk

    # -- the originals `on_empty` returns for a pre-chunk get its title too --
    for chunk in _iter_pre_chunk_outputs(iter_tracked_pre_chunks(), on_empty=on_empty):
        yield _with_section_title(chunk, section_title)
        del chunk


class _SectionTitleTracker:
    """Follows the element-stream to tell which title each part of it falls under.

    One tracker is used for the whole stream, because a section continues after an element that
    `skip_element_types` passes through.
    """

    def __init__(self) -> None:
        self._title: Optional[str] = None
        self._is_in_next_document = is_in_next_source_document()

    def advance(self, elements: Iterable[Element]) -> Optional[str]:
        """Move past `elements`, the next ones in the stream, and return the title they start under.

        Elements without text do not count as the start, so a page-break or image just before a
        title does not assign its section to the one before.
        """
        title_at_start: Optional[str] = None
        has_started = False
        for element in elements:
            # -- a title says nothing about the next source document --
            if self._is_in_next_document(element):
                self._title = None
            if not element.text.strip():
                continue
            if is_title(element):
                self._title = " ".join(element.text.split())[:SECTION_TITLE_MAX_CHARS].rstrip()
            if not has_started:
                title_at_start = self._title
                has_started = True
        return title_at_start if has_started else self._title


def _with_section_title(element: Element, section_title: Optional[str]) -> Element:
    """Return `element` with its section-title set, on a copy because it can be the caller's."""
    if section_title is None:
        return element
    element = copy(element)
    element.metadata = copy(element.metadata)
    element.metadata.section_title = section_title
    return element


class _ByTitleChunkingOptions(ChunkingOptions):
    """Adds the by-title-specific chunking options to the base case.

    `by_title`-specific options:

    include_section_title
        Record the title each chunk falls under in its `.metadata.section_title`.
    combine_text_under_n_chars
        A remedy to over-chunking caused by elements mis-identified as Title elements.
        Every Title element would start a new chunk and this setting mitigates that, at the
        expense of sometimes violating legitimate semantic boundaries.
    multipage_sections
        Indicates that page-boundaries should not be respected while chunking, i.e. elements
        appearing on two different pages can appear in the same chunk.
    """

    @cached_property
    def include_section_title(self) -> bool:
        """When True, add the title each chunk falls under to its metadata."""
        return bool(self._kwargs.get("include_section_title"))

    @cached_property
    def skip_element_types(self) -> frozenset[str]:
        """Accept serialized categories and explicit image aliases, not raw layout labels."""
        names = self._kwargs.get("skip_element_types")
        if names is None:
            return frozenset()
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("'skip_element_types' must be a list of element type names")
        categories = {cls.category for cls in TYPE_TO_TEXT_ELEMENT_MAP.values()}
        categories.update(("CheckBox", TableChunk.category))
        resolved = frozenset("Image" if name in ("Figure", "Picture") else name for name in names)
        unknown = resolved - categories
        if unknown:
            raise ValueError(
                f"Unknown type(s) in 'skip_element_types': {', '.join(sorted(unknown))}"
            )
        return resolved

    @property
    def boundary_predicates(self) -> tuple[BoundaryPredicate, ...]:
        """The semantic-boundary detectors to be applied to break pre-chunks.

        For the `by_title` strategy these are sections indicated by a title (section-heading), an
        explicit section metadata item (only present for certain document types), and optionally
        page boundaries. Each run between skipped elements needs its own page tracker.
        """

        def iter_boundary_predicates() -> Iterator[BoundaryPredicate]:
            yield is_title
            if not self.multipage_sections:
                yield is_on_next_page()

        return tuple(iter_boundary_predicates())

    @property
    def combine_across_pages(self) -> bool:
        """Combining small pre-chunks must not undo a page-boundary break."""
        return self.multipage_sections

    @cached_property
    def combine_text_under_n_chars(self) -> int:
        """Combine consecutive text pre-chunks if former is smaller than this and both will fit.

        - Does not combine text chunks if together they would exceed the chunking window.
        - Defaults to `max_characters` when not specified.
        - Is reduced to `new_after_n_chars` when it exceeds that value.
        """
        # -- `combine_text_under_n_chars` defaults to `max_characters` when not specified --
        combine_text_under_n_chars = self.requested_combine_text_under_n_chars

        # -- `new_after_n_chars` (the soft-max) is the effective ceiling; combining up to a
        # -- larger value would only produce chunks larger than the caller asked for --
        return min(combine_text_under_n_chars, self.soft_max)

    @cached_property
    def pre_chunks_are_combined(self) -> bool:
        """`_chunk_by_title()` combines pre-chunks before they become chunks."""
        return True

    @cached_property
    def requested_combine_text_under_n_chars(self) -> int:
        """The value the caller specified, before it is capped at `new_after_n_chars`.

        This is the value validated against `max_characters`, and the one used to report an
        invalid request, so the caller sees the number they passed rather than the capped value.
        """
        arg_value = self._kwargs.get("combine_text_under_n_chars")
        return self.hard_max if arg_value is None else arg_value

    def _validate(self) -> None:
        """Raise ValueError if request option-set is invalid."""
        # -- start with base-class validations --
        super()._validate()

        # -- validate and snapshot the caller's list before lazy iteration starts --
        _ = self.skip_element_types

        # -- `combine_text_under_n_chars == 0` is valid (suppresses chunk combination)
        # -- but a negative value is not
        if self.requested_combine_text_under_n_chars < 0:
            raise ValueError(
                f"'combine_text_under_n_chars' argument must be >= 0,"
                f" got {self.requested_combine_text_under_n_chars}"
            )

        # -- `combine_text_under_n_chars` > `max_characters` can produce behavior confusing to
        # -- users. The chunking behavior would be no different than when
        # -- `combine_text_under_n_chars == max_characters`, but if `max_characters` is left to
        # -- default (500) then it can look like chunk-combining isn't working.
        if self.requested_combine_text_under_n_chars > self.hard_max:
            raise ValueError(
                f"'combine_text_under_n_chars' argument must not exceed `max_characters`"
                f" value, got {self.requested_combine_text_under_n_chars} > {self.hard_max}"
            )
