"""Chunking objects not specific to a particular chunking strategy."""

from __future__ import annotations

import collections
import copy
import heapq
import itertools
import math
import uuid
from functools import cached_property, lru_cache
from typing import Any, Callable, DefaultDict, Iterable, Iterator, NamedTuple, Sequence, cast

import regex
from lxml.etree import ParserError, tostring
from lxml.html import fragment_fromstring
from typing_extensions import Self, TypeAlias

from unstructured.common.html_table import HtmlCell, HtmlRow, HtmlTable, _format_td
from unstructured.documents.coordinates import Orientation
from unstructured.documents.elements import (
    CodeSnippet,
    CompositeElement,
    ConsolidationStrategy,
    CoordinatesMetadata,
    DataSourceMetadata,
    Element,
    ElementMetadata,
    Image,
    PageBreak,
    Point,
    Table,
    TableChunk,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common.metadata import attachment_identity

# ================================================================================================
# MODEL
# ================================================================================================

CHUNK_MAX_CHARS_DEFAULT: int = 500
"""Hard-max chunk-length when no explicit value specified in `max_characters` argument.

Provided for reference only, for example so the ingest CLI can advertise the default value in its
UI. External chunking-related functions (e.g. in ingest or decorators) should use
`max_characters: int | None = None` and not apply this default themselves. Only
`ChunkingOptions.max_characters` should apply a default value.
"""

CHUNK_MULTI_PAGE_DEFAULT: bool = True
"""When False, respect page-boundaries (no two elements from different page in same chunk).

Only operative for "by_title" chunking strategy.
"""

SPLIT_ORIG_ELEMENTS_MAX_CHARS: int = 1_000_000
"""Largest element, in characters of text, HTML and image payload, whose split chunks keep it.

Every chunk split from an oversized element carries that whole element in
`.metadata.orig_elements`, so serialized output grows with the square of the element size. Chunks
split from a larger element get no `.metadata.orig_elements`.
"""

SENTENCE_LOOKAHEAD_CHARS: int = 100
"""Characters after the chunking window considered when locating sentences inside it."""

SENTENCE_BLOCK_CHARS: int = 2_000
"""Sentence ends in an element's text are found in blocks of this many characters, once each."""

SENTENCE_BLOCK_CONTEXT_CHARS: int = 200
"""Characters before a block given to the sentence model so a block does not start blind."""

SENTENCE_LOOKBACK_MAX_CHARS: int = 16_000
"""A sentence longer than this is split between words, like one that overflows the window."""

BoundaryPredicate: TypeAlias = Callable[[Element], bool]
"""Detects when element represents crossing a semantic boundary like section or page."""

TextAndHtml: TypeAlias = tuple[str, str]


class TokenCounter:
    """Token counting using tiktoken for token-based chunking.

    Lazily imports tiktoken only when token counting is first used.
    """

    def __init__(self, tokenizer: str):
        self._tokenizer_name = tokenizer

    @cached_property
    def _encoder(self):
        """Lazily initialize the tiktoken encoder."""
        import tiktoken

        try:
            # -- try as model name first (e.g., "gpt-4") --
            return tiktoken.encoding_for_model(self._tokenizer_name)
        except KeyError:
            # -- fall back to encoding name (e.g., "cl100k_base") --
            return tiktoken.get_encoding(self._tokenizer_name)

    def count(self, text: str) -> int:
        """Return the number of tokens in `text`."""
        return len(self._encoder.encode_ordinary(text))

    @cached_property
    def max_token_bytes(self) -> int:
        """Longest byte length of any single token in this encoding.

        Tokens partition the encoded text with at most `max_token_bytes` characters per token
        (each character occupies at least one byte), so `ceil(len(text) / max_token_bytes)` is a
        valid lower bound on its token count. That bound lets a caller reject an oversized text
        without tokenizing or encoding it, even though a prefix's token count is not an upper
        bound on the whole (see `_fits_token_budget`).

        The vocabulary traversal is shared process-wide per resolved encoding, so counters built
        repeatedly for the same tokenizer (e.g. one per oversized HTML cell) traverse it once.
        """
        return _max_token_bytes_for_encoding(self._encoder)

    def validate(self) -> None:
        """Resolve the tokenizer now, raising if it is unknown or tiktoken is not installed.

        The encoder is otherwise resolved on the first `count()`. The list-form chunkers drive
        the whole pipeline during the call, so they hit that immediately, but the `iter_*` forms
        return before anything is counted. Forcing resolution during option validation keeps
        both forms raising at the same call site.
        """
        _ = self._encoder


@lru_cache(maxsize=None)
def _max_token_bytes_for_encoding(_encoder: Any) -> int:
    """Longest byte length of any single token in `_encoder`'s vocabulary.

    Keyed by the encoding object, which tiktoken caches and returns as a process-wide singleton
    for a given encoding name, so every counter for that tokenizer shares one traversal. The
    bound is immutable for a resolved encoding, which makes the shared cache safe.

    `_encoder` is excluded from the public name because lru_cache keys on the object itself and
    the parameter is only used to reach the vocabulary.
    """
    longest = 1
    for token_id in range(_encoder.n_vocab):
        try:
            longest = max(longest, len(_encoder.decode_single_token_bytes(token_id)))
        except KeyError:
            continue  # -- special-token ids are not part of the ordinary byte tokens --
    return longest


# ================================================================================================
# CHUNKING OPTIONS
# ================================================================================================


class ChunkingOptions:
    """Specifies parameters of optional chunking behaviors.

    Parameters
    ----------
    max_characters
        Hard-maximum text-length of chunk. A chunk longer than this will be split mid-text and be
        emitted as two or more chunks. Mutually exclusive with `max_tokens`.
    max_tokens
        Hard-maximum token count of chunk. A chunk with more tokens than this will be split mid-text
        and be emitted as two or more chunks. Requires `tokenizer` to be specified. Mutually
        exclusive with `max_characters`.
    new_after_n_chars
        Preferred approximate chunk size. A chunk composed of elements totalling this size or
        greater is considered "full" and will not be enlarged by adding another element, even if it
        will fit within the remaining `max_characters` for that chunk. Defaults to `max_characters`
        when not specified, which effectively disables this behavior. Specifying 0 for this
        argument causes each element to appear in a chunk by itself (although an element with text
        longer than `max_characters` will be still be split into two or more chunks).
    new_after_n_tokens
        Token-based equivalent of `new_after_n_chars`. Preferred approximate chunk size in tokens.
        Requires `tokenizer` and `max_tokens` to be specified.
    combine_text_under_n_chars
        Provides a way to "recombine" small chunks formed by breaking on a semantic boundary. Only
        relevant for a chunking strategy that specifies higher-level semantic boundaries to be
        respected, like "section" or "page". Recursively combines two adjacent pre-chunks when the
        first pre-chunk is smaller than this threshold. "Recursively" here means the resulting
        pre-chunk can be combined with the next pre-chunk if it is still under the length threshold.
        Defaults to `max_characters` which combines chunks whenever space allows. Specifying 0 for
        this argument suppresses combining of small chunks. Note this value is "capped" at the
        `new_after_n_chars` value since a value higher than that would not change this parameter's
        effect.
    overlap
        Specifies the length of a string ("tail") to be drawn from each chunk and prefixed to the
        next chunk as a context-preserving mechanism. By default, this only applies to split-chunks
        where an oversized element is divided into multiple chunks by text-splitting. The length is
        in characters, or in tokens when token-based chunking is configured (`max_tokens` with
        `tokenizer`).
    overlap_all
        Default: `False`. When `True`, apply overlap between "normal" chunks formed from whole
        elements and not subject to text-splitting. Use this with caution as it entails a certain
        level of "pollution" of otherwise clean semantic chunk boundaries. In token-based
        chunking the tail starts at a word boundary or, for supported scripts written without
        spaces, a grapheme boundary. It is omitted when no eligible suffix fits.
    repeat_table_headers
        Default: `True`. When `True`, repeated table-header behavior is enabled for chunked table
        continuations. Specify `False` to opt out and preserve legacy table-chunk behavior.
    isolate_table
        Default: `True`. When `True`, `Table` and `TableChunk` elements are always staged in
        their own pre-chunk and never combined with adjacent non-table elements. Specify
        `False` to allow tables to share pre-chunks with adjacent elements (the pre-#4307
        behavior), which is sometimes useful when downstream consumers expect mixed-content
        composite chunks.
    split_on_sentences
        Default: `False`. When `True`, an oversized text element is split at the end of the last
        sentence that fits in the chunking window rather than at the last word that fits. Falls back
        to `text_splitting_separators` when no sentence ends inside the window, so `max_characters`
        and `max_tokens` are still hard limits. Does not apply to tables or code.
    text_splitting_separators
        A sequence of strings like `("\n", " ")` to be used as target separators during
        text-splitting. Text-splitting only applies to splitting an oversized element into two or
        more chunks. These separators are tried in the specified order until one is found in the
        string to be split. The default separator is `""` which matches between any two characters.
        This separator should not be specified in this sequence because it is always the separator
        of last-resort. Note that because the separator is removed during text-splitting, only
        whitespace character sequences are suitable.
    tokenizer
        The tokenizer to use for token-based chunking. Can be either an encoding name (e.g.,
        "cl100k_base") or a model name (e.g., "gpt-4"). Required when using `max_tokens`.
    """

    def __init__(self, **kwargs: Any):
        self._kwargs = kwargs

    @classmethod
    def new(cls, **kwargs: Any) -> Self:
        """Return instance or raises `ValueError` on invalid arguments like overlap > max_chars."""
        self = cls(**kwargs)
        self._validate()
        return self

    @cached_property
    def boundary_predicates(self) -> tuple[BoundaryPredicate, ...]:
        """The semantic-boundary detectors to be applied to break pre-chunks.

        Overridden by sub-typs to provide semantic-boundary isolation behaviors.
        """
        return ()

    @property
    def clear_overlap_on_semantic_boundary(self) -> bool:
        """When True, drop carried overlap_prefix whenever a semantic boundary triggers a flush."""
        return False

    @property
    def combine_across_pages(self) -> bool:
        """When False, `PreChunkCombiner` never combines pre-chunks from different pages."""
        return True

    @cached_property
    def combine_text_under_n_chars(self) -> int:
        """Combine two consecutive text pre-chunks if first is smaller than this and both will fit.

        Default applied here is `0` which essentially disables chunk combining. Must be overridden
        by subclass where combining behavior is supported.
        """
        arg_value = self._kwargs.get("combine_text_under_n_chars")
        return arg_value if arg_value is not None else 0

    @cached_property
    def pre_chunks_are_combined(self) -> bool:
        """Whether pre-chunks pass through `PreChunkCombiner` before they become chunks.

        In token mode the combiner derives overlap from the preceding combined pre-chunk.
        It can keep the builder's prefix if replacing it would split a group. For a singleton
        table with isolation disabled, the builder reserves space instead of computing a tail.
        Override this default (`False`) in strategies that use the combiner.
        """
        return False

    @cached_property
    def hard_max(self) -> int:
        """The maximum size for a chunk (in characters or tokens depending on mode).

        A pre-chunk will only exceed this size when it contains exactly one element which by itself
        exceeds this size. Such a pre-chunk is subject to mid-text splitting later in the chunking
        process.
        """
        if self.use_token_counting:
            # -- token-based chunking: max_tokens is required and validated --
            return self._kwargs["max_tokens"]

        arg_value = self._kwargs.get("max_characters")
        return arg_value if arg_value is not None else CHUNK_MAX_CHARS_DEFAULT

    @cached_property
    def include_orig_elements(self) -> bool:
        """When True, add original elements from pre-chunk to `.metadata.orig_elements` of chunk.

        Default value is `True`.
        """
        arg_value = self._kwargs.get("include_orig_elements")
        return True if arg_value is None else bool(arg_value)

    @cached_property
    def multipage_sections(self) -> bool:
        """Whether by-title chunking allows a section to span pages."""
        arg_value = self._kwargs.get("multipage_sections")
        return CHUNK_MULTI_PAGE_DEFAULT if arg_value is None else bool(arg_value)

    @cached_property
    def repeat_table_headers(self) -> bool:
        """When True, repeat detected table headers in continuation table chunks.

        Default value is `True`.
        """
        arg_value = self._kwargs.get("repeat_table_headers")
        return True if arg_value is None else bool(arg_value)

    @cached_property
    def skip_table_chunking(self) -> bool:
        """When True, Table elements are passed through without chunking.

        Default value is `False`.
        """
        arg_value = self._kwargs.get("skip_table_chunking")
        return False if arg_value is None else bool(arg_value)

    @cached_property
    def isolate_table(self) -> bool:
        """When True, `Table`/`TableChunk` elements are staged in their own pre-chunk.

        Default value is `True`. When `False`, table-family elements are allowed to share a
        pre-chunk with adjacent non-table elements (and may be merged by `PreChunkCombiner`),
        restoring the pre-#4307 behavior.
        """
        arg_value = self._kwargs.get("isolate_table")
        return True if arg_value is None else bool(arg_value)

    @cached_property
    def inter_chunk_overlap(self) -> int:
        """Amount of overlap to add between chunks, in the configured chunking units.

        Characters in character-based chunking, tokens in token-based chunking (`max_tokens` with
        `tokenizer`). This applies only to boundaries between chunks formed from whole elements and
        not to text-splitting boundaries that arise from splitting an oversized element.
        """
        overlap_all_arg = self._kwargs.get("overlap_all")
        return self.overlap if overlap_all_arg else 0

    @cached_property
    def overlap(self) -> int:
        """The amount of text to overlap between chunks, in the configured chunking units.

        Characters in character-based chunking, tokens in token-based chunking (`max_tokens` with
        `tokenizer`). The actual overlap is approximate in token mode and may be smaller than the
        requested amount in either mode.
        """
        overlap_arg = self._kwargs.get("overlap")
        return overlap_arg or 0

    @cached_property
    def soft_max(self) -> int:
        """A pre-chunk of this size or greater is considered full.

        Note that while a value of `0` is valid, it essentially disables chunking by putting
        each element into its own chunk.
        """
        hard_max = self.hard_max

        if self.use_token_counting:
            new_after_n_tokens_arg = self._kwargs.get("new_after_n_tokens")
            # -- default value is == max_tokens --
            if new_after_n_tokens_arg is None:
                return hard_max
            # -- new_after_n_tokens > max_tokens behaves the same as ==max_tokens --
            if new_after_n_tokens_arg > hard_max:
                return hard_max
            return new_after_n_tokens_arg

        new_after_n_chars_arg = self._kwargs.get("new_after_n_chars")

        # -- default value is == max_characters --
        if new_after_n_chars_arg is None:
            return hard_max

        # -- new_after_n_chars > max_characters behaves the same as ==max_characters --
        if new_after_n_chars_arg > hard_max:
            return hard_max

        # -- otherwise, give them what they asked for --
        return new_after_n_chars_arg

    @cached_property
    def split(self) -> _TextSplitter:
        """A text-splitting function suitable for splitting the text of an oversized pre-chunk.

        The function is pre-configured with the chosen chunking window size and any other applicable
        options specified by the caller as part of this chunking-options instance.
        """
        return _TextSplitter(self)

    @cached_property
    def split_on_sentences(self) -> bool:
        """When True, prefer the end of a sentence when splitting the text of an oversized element.

        Default value is `False`.
        """
        arg_value = self._kwargs.get("split_on_sentences")
        return False if arg_value is None else bool(arg_value)

    @cached_property
    def split_prose(self) -> _TextSplitter:
        """Like `.split`, but respects sentence boundaries when `.split_on_sentences` is True.

        Kept separate from `.split` because table text and code have no sentences to respect.
        """
        return (
            _TextSplitter(self, split_on_sentences=True) if self.split_on_sentences else self.split
        )

    @cached_property
    def text_separator(self) -> str:
        """The string to insert between elements when concatenating their text for a chunk.

        Right now this is just "\n\n" (a blank line in plain text), but having this here rather
        than as a module-level constant provides a way for us to easily make it user-configurable
        in future if we want to.
        """
        return "\n\n"

    @cached_property
    def text_splitting_separators(self) -> tuple[str, ...]:
        """Sequence of text-splitting target strings to be used in order of preference."""
        text_splitting_separators_arg = self._kwargs.get("text_splitting_separators")
        return (
            ("\n", " ")
            if text_splitting_separators_arg is None
            else tuple(text_splitting_separators_arg)
        )

    @cached_property
    def token_counter(self) -> TokenCounter | None:
        """The token counter for token-based chunking, or None for character-based chunking."""
        tokenizer = self._kwargs.get("tokenizer")
        return TokenCounter(tokenizer) if tokenizer else None

    @cached_property
    def use_token_counting(self) -> bool:
        """True when token-based chunking is configured, False for character-based."""
        return self._kwargs.get("max_tokens") is not None

    def measure(self, text: str) -> int:
        """Return the size of `text` in the configured units (characters or tokens)."""
        if self.use_token_counting and self.token_counter:
            return self.token_counter.count(text)
        return len(text)

    def _validate(self) -> None:
        """Raise ValueError if requestion option-set is invalid."""
        max_tokens = self._kwargs.get("max_tokens")
        max_characters = self._kwargs.get("max_characters")
        tokenizer = self._kwargs.get("tokenizer")

        # -- max_tokens and max_characters are mutually exclusive --
        if max_tokens is not None and max_characters is not None:
            raise ValueError(
                "'max_tokens' and 'max_characters' are mutually exclusive;"
                " specify one or the other, not both"
            )

        # -- max_tokens requires tokenizer. An empty string is rejected along with `None`: it is
        # -- not `None` so it would pass this check, but `token_counter` is `None` for any falsey
        # -- tokenizer, which silently sends `measure()` down the character-counting path and
        # -- enforces `max_tokens` as a count of characters.
        if max_tokens is not None and not tokenizer:
            raise ValueError("'tokenizer' is required when using 'max_tokens'")

        # -- max_tokens must be positive --
        if max_tokens is not None and max_tokens <= 0:
            raise ValueError(f"'max_tokens' argument must be > 0, got {max_tokens}")

        # -- new_after_n_tokens requires max_tokens --
        new_after_n_tokens = self._kwargs.get("new_after_n_tokens")
        if new_after_n_tokens is not None and max_tokens is None:
            raise ValueError("'new_after_n_tokens' requires 'max_tokens' to be specified")

        # -- new_after_n_tokens must be non-negative --
        if new_after_n_tokens is not None and new_after_n_tokens < 0:
            raise ValueError(
                f"'new_after_n_tokens' argument must be >= 0, got {new_after_n_tokens}"
            )

        # -- chunking window must have positive length --
        hard_max = self.hard_max
        if hard_max <= 0:
            raise ValueError(f"'max_characters' argument must be > 0, got {hard_max}")

        # -- a negative value for `new_after_n_chars` is assumed to be a mistake the caller will
        # -- want to know about
        new_after_n_chars = self._kwargs.get("new_after_n_chars")
        if new_after_n_chars is not None and new_after_n_chars < 0:
            raise ValueError(f"'new_after_n_chars' argument must be >= 0, got {new_after_n_chars}")

        # -- `skip_table_chunking` requires `isolate_table` because the pass-through path only
        # -- fires when the pre-chunk contains a single `Table` element. With isolation disabled,
        # -- tables can fold into `CompositeElement` alongside neighbors and the skip would be
        # -- silently ignored, breaking the contract.
        if self.skip_table_chunking and not self.isolate_table:
            raise ValueError(
                "'skip_table_chunking=True' requires 'isolate_table=True' (the default);"
                " tables cannot be passed through unchanged while also sharing a pre-chunk with"
                " adjacent elements"
            )

        # -- a negative `overlap` is a caller mistake, not a smaller overlap: on the
        # -- character-split path it moves the remainder's start past the end of the fragment and
        # -- silently deletes that many characters from the document, and with `overlap_all=True`
        # -- `_text[-overlap:]` becomes a forward slice that repeats most of the chunk instead of
        # -- its tail. Reject it here, as `new_after_n_chars` already is.
        overlap_arg = self._kwargs.get("overlap")
        if overlap_arg is not None and overlap_arg < 0:
            raise ValueError(f"'overlap' argument must be >= 0, got {overlap_arg}")

        # -- overlap must be less than max-chars or the chunk text will never be consumed --
        if self.overlap >= hard_max:
            raise ValueError(
                f"'overlap' argument must be less than `max_characters`,"
                f" got {self.overlap} >= {hard_max}"
            )

        # -- an unknown tokenizer is an invalid option, so surface it here with the rest rather
        # -- than on the first token count. Otherwise `chunk_*()` raises during the call (it
        # -- counts immediately) while `iter_chunk*()` raises whenever the caller first advances
        # -- the generator it returned. Only checked when token counting is actually in use,
        # -- matching `measure()`; a `tokenizer` passed without `max_tokens` goes unused. The
        # -- check above guarantees a counter exists whenever token counting is in use.
        if self.use_token_counting and self.token_counter is not None:
            self.token_counter.validate()


# ================================================================================================
# TABLE ISOLATION (SHARED PRECHECKS)
# ================================================================================================
# Tables are always staged alone in a pre-chunk so downstream splitting can emit `Table` /
# `TableChunk` elements instead of folding them into `CompositeElement` with surrounding text.
# See GitHub issue #3921 and the chunking strategy docs for rationale.


def _element_is_table_family(element: Element) -> bool:
    """True when ``element`` is a `Table` or a concrete subtype such as `TableChunk`.

    Subclasses share the same isolation contract: they must not share a pre-chunk with arbitrary
    text elements, and two table-bearing sequences must not be merged by `PreChunkCombiner`.
    """
    return isinstance(element, Table)


def _elements_contain_table_family(elements: Iterable[Element]) -> bool:
    """True when ``elements`` already includes at least one table-family element."""
    return any(_element_is_table_family(e) for e in elements)


def _table_isolation_forbids_side_by_side_merge(
    left: Iterable[Element],
    right: Iterable[Element],
) -> bool:
    """True when a proposed merge of two element streams must be rejected for table isolation.

    If either side already contains a table, the combiner must flush before accepting the other
    side. This keeps `combine_text_under_n_chars` from concatenating a table pre-chunk with
    neighboring narrative pre-chunks.
    """
    return _elements_contain_table_family(left) or _elements_contain_table_family(right)


# ================================================================================================
# PRE-CHUNKER
# ================================================================================================


class PreChunker:
    """Gathers sequential elements into pre-chunks as length constraints allow.

    The pre-chunker's responsibilities are:

    - **Segregate semantic units.** Identify semantic unit boundaries and segregate elements on
      either side of those boundaries into different sections. In this case, the primary indicator
      of a semantic boundary is a `Title` element. A page-break (change in page-number) is also a
      semantic boundary when `multipage_sections` is `False`.

    - **Minimize chunk count for each semantic unit.** Group the elements within a semantic unit
      into sections as big as possible without exceeding the chunk window size.

    - **Minimize chunks that must be split mid-text.** Precompute the text length of each section
      and only produce a section that exceeds the chunk window size when there is a single element
      with text longer than that window.

    A Table element is placed into a section by itself. CheckBox elements are dropped.

    The "by-title" strategy specifies breaking on section boundaries; a `Title` element indicates
    a new "section", hence the "by-title" designation.
    """

    def __init__(self, elements: Iterable[Element], opts: ChunkingOptions):
        self._elements = elements
        self._opts = opts

    @classmethod
    def iter_pre_chunks(
        cls, elements: Iterable[Element], opts: ChunkingOptions
    ) -> Iterator[PreChunk]:
        """Generate pre-chunks from the element-stream provided on construction."""
        return cls(elements, opts)._iter_pre_chunks()

    def _iter_pre_chunks(self) -> Iterator[PreChunk]:
        """Generate pre-chunks from the element-stream provided on construction.

        A *pre-chunk* is the largest sub-sequence of elements that will both fit within the
        chunking window and respects the semantic boundary rules of the chunking strategy. When a
        single element exceeds the chunking window size it is placed in a pre-chunk by itself and
        is subject to mid-text splitting in the second phase of the chunking process.
        """
        pre_chunk_builder = PreChunkBuilder(self._opts)
        is_in_next_document = is_in_next_source_document()

        for element in self._elements:
            # -- an attachment, or an element of another file, starts a new source document. Its
            # -- text never shares a chunk with, or takes overlap from, the document before it --
            is_document_boundary = is_in_next_document(element)
            is_semantic_boundary = self._is_in_new_semantic_unit(element) or is_document_boundary
            # -- start new pre-chunk when necessary to uphold segregation guarantees --
            if (
                is_semantic_boundary
                # -- or when next element won't fit --
                or not pre_chunk_builder.will_fit(element)
            ):
                yield from pre_chunk_builder.flush()
                if is_document_boundary:
                    pre_chunk_builder.start_next_source_document()
                elif is_semantic_boundary and self._opts.clear_overlap_on_semantic_boundary:
                    pre_chunk_builder.clear_overlap()

            # -- add this element to the work-in-progress (WIP) pre-chunk --
            pre_chunk_builder.add_element(element)

        # -- flush "tail" pre-chunk, any partially-filled pre-chunk after last element is
        # -- processed
        yield from pre_chunk_builder.flush()

    @cached_property
    def _boundary_predicates(self) -> tuple[BoundaryPredicate, ...]:
        """The semantic-boundary detectors to be applied to break pre-chunks."""
        return self._opts.boundary_predicates

    def _is_in_new_semantic_unit(self, element: Element) -> bool:
        """True when `element` begins a new semantic unit such as a section or page."""
        # -- all detectors need to be called to update state and avoid double counting
        # -- boundaries that happen to coincide, like Table and new section on same element.
        # -- Using `any()` would short-circuit on first True.
        semantic_boundaries = [pred(element) for pred in self._boundary_predicates]
        return any(semantic_boundaries)


class _MetadataOnlyImage(Image):
    """Consolidation inputs for an empty-image run when originals are excluded."""

    def __init__(self, image: Image):
        super().__init__(text="")
        self.field_values: dict[str, list[Any]] = {}
        self._unique_values: dict[str, dict[Any, None]] = {}
        self._record_ids: dict[str, dict[str, set[Any]]] = {}
        # -- all images of a run are from the same document, since a pre-chunk never spans two --
        self.source_document = _source_document(image)
        self.add(image)

    def add(self, image: Image) -> None:
        strategies = ConsolidationStrategy.field_consolidation_strategies()
        CS = ConsolidationStrategy
        for name, value in image.metadata.known_fields.items():
            if value is None:
                continue
            strategy = strategies[name]
            if strategy is CS.DROP:
                continue
            if strategy is CS.FIRST:
                self.field_values.setdefault(name, [value])
            elif strategy is CS.MIN:
                kept = self.field_values.setdefault(name, [value])
                kept[0] = min(kept[0], value)
            elif strategy is CS.MAX:
                kept = self.field_values.setdefault(name, [value])
                kept[0] = max(kept[0], value)
            elif strategy is CS.LIST_CONCATENATE:
                self.field_values.setdefault(name, [[]])[0].extend(value)
            elif strategy is CS.LIST_UNIQUE:
                unique = self._unique_values.setdefault(name, {})
                kept = self.field_values.setdefault(name, [[]])[0]
                for item in value:
                    if item not in unique:
                        unique[item] = None
                        kept.append(item)
            elif strategy is CS.STRING_CONCATENATE:
                # Keep individual values: stripping a partially joined string would lose
                # the separators contributed by empty values at either end of a run.
                self.field_values.setdefault(name, []).append(value)
            elif strategy is CS.DICT_LIST_UNIQUE:
                merged = self.field_values.setdefault(name, [{}])[0]
                record_ids = self._record_ids.setdefault(name, {})
                for key, records in value.items():
                    kept = merged.setdefault(key, [])
                    seen = record_ids.setdefault(key, set())
                    for record in records:
                        record_id = tuple(sorted(record.items()))
                        if record_id not in seen:
                            seen.add(record_id)
                            kept.append(record)
            else:
                raise NotImplementedError(f"metadata field {name!r} has no consolidation strategy")


class _SegmentTimeRange(NamedTuple):
    """Source-segment bounds, without carrying unrelated element metadata."""

    start: float | None = None
    end: float | None = None

    def merge(self, other: _SegmentTimeRange) -> _SegmentTimeRange:
        """Return the enclosing range, retaining zero and independently absent bounds."""
        starts = (value for value in (self.start, other.start) if value is not None)
        ends = (value for value in (self.end, other.end) if value is not None)
        return _SegmentTimeRange(min(starts, default=None), max(ends, default=None))

    @classmethod
    def from_element(cls, element: Element) -> _SegmentTimeRange:
        """Read bounds from an ordinary element or a compressed empty-image run."""
        if isinstance(element, _MetadataOnlyImage):
            return cls(
                element.field_values.get("segment_start_seconds", [None])[0],
                element.field_values.get("segment_end_seconds", [None])[0],
            )
        return cls(element.metadata.segment_start_seconds, element.metadata.segment_end_seconds)


class _SegmentTimeSpan(NamedTuple):
    """The text offsets covered by one source interval in an overlap prefix."""

    start: int
    end: int
    time_range: _SegmentTimeRange


class PreChunkBuilder:
    """An element accumulator suitable for incrementally forming a pre-chunk.

    Provides the trial method `.will_fit()` a pre-chunker can use to determine whether it should add
    the next element in the element stream.

    `.flush()` is used to build a PreChunk object from the accumulated elements. This method
    returns an iterator that generates zero-or-one `PreChunk` object and is used like so:

        yield from builder.flush()

    If no elements have been accumulated, no `PreChunk` instance is generated. Flushing the builder
    clears the elements it contains so it is ready to build the next pre-chunk.
    """

    def __init__(self, opts: ChunkingOptions) -> None:
        self._opts = opts
        self._separator_len = len(opts.text_separator)
        # The last trial prefix becomes the current prefix after admission. Reuse its exact
        # count without assuming token counts are additive; retain only one entry per builder.
        self._measure_token_text = lru_cache(maxsize=1)(opts.measure)
        self._elements: list[Element] = []
        self._contains_table = False
        # -- ordinal of the source document the elements being accumulated belong to --
        self._source_document = 0
        # A table rejected on admission will start the next pre-chunk. Keep its sizing
        # through that flush so a trial against the following element can reuse it.
        self._pending_row_split: _TableChunker | None = None

        # -- overlap is only between pre-chunks so starts empty --
        self._overlap_prefix: str = ""
        # -- tokens held free for an incoming overlap whose text is not known yet (token mode, --
        # -- by-title combining); zero when the prefix text is in `self._overlap_prefix` --
        self._overlap_reserve: int = 0
        self._overlap_time_spans: tuple[_SegmentTimeSpan, ...] = ()
        # -- only includes non-empty element text, e.g. PageBreak.text=="" is not included --
        self._text_segments: list[str] = []
        # -- combined length of text-segments, not including separators --
        self._text_len: int = 0

    def add_element(self, element: Element) -> None:
        """Add `element` to this section."""
        self._contains_table = self._contains_table or _element_is_table_family(element)
        # -- do not prefix a table-only pre-chunk with narrative overlap from the prior chunk --
        if (
            self._opts.isolate_table
            and len(self._elements) == 0
            and _element_is_table_family(element)
        ):
            self.clear_overlap()

        if (
            not self._opts.include_orig_elements
            and isinstance(element, Image)
            and not element.text.strip()
        ):
            if self._elements and isinstance(self._elements[-1], _MetadataOnlyImage):
                self._elements[-1].add(element)
            else:
                self._elements.append(_MetadataOnlyImage(element))
        else:
            self._elements.append(element)
        if element.text:
            self._text_segments.append(element.text)
            # -- only track char-based length; token-based length computed on demand --
            self._text_len += len(element.text)

    def clear_overlap(self) -> None:
        """Discard any pending overlap tail carried from the previous pre-chunk."""
        self._overlap_prefix = ""
        self._overlap_reserve = 0
        self._overlap_time_spans = ()
        self._text_segments = []
        self._text_len = 0

    def start_next_source_document(self) -> None:
        """Mark the elements added from here on as coming from the next source document.

        Called on an empty builder (just flushed). No overlap is carried into the new document and
        the pre-chunks it forms are never combined with those of the prior document.
        """
        self.clear_overlap()
        self._source_document += 1

    def flush(self) -> Iterator[PreChunk]:
        """Generate zero-or-one `PreChunk` object and clear the accumulator.

        Suitable for use to emit a PreChunk when the maximum size has been reached or a semantic
        boundary has been reached. Also to clear out a terminal pre-chunk at the end of an element
        stream.
        """
        elements = self._elements

        if not elements:
            return

        # -- copy element list, don't use original or it may change contents as builder proceeds --
        pre_chunk = PreChunk(
            elements,
            self._overlap_prefix,
            self._opts,
            source_document=self._source_document,
            overlap_time_spans=self._overlap_time_spans,
        )
        if self._pending_row_split is not None and self._pending_row_split._table is elements[0]:
            pre_chunk._unprefixed_table = self._pending_row_split
            self._pending_row_split = None
        # -- clear builder before yield so we're not sensitive to the timing of how/when this
        # -- iterator is exhausted and can add elements for the next pre-chunk immediately.
        # -- table tails must not prefix the following narrative pre-chunk (overlap_all) --
        if (
            self._opts.isolate_table
            and len(elements) == 1
            and _element_is_table_family(elements[0])
        ):
            # -- a discarded tail is never sized: under token counting that would tokenize a --
            # -- whole table only to throw the result away --
            self._reset_state("", overlap_reserve=0)
        elif (
            self._opts.use_token_counting
            and self._opts.pre_chunks_are_combined
            and len(elements) == 1
            and isinstance(elements[0], Table)
            and (elements[0].text or "").strip()
        ):
            # -- `PreChunkCombiner` (by-title) can derive the prefix from the finalized pre-chunk
            # -- even when `combine_text_under_n_chars` is zero. Under token counting a
            # -- table's tail is measured on the text of the rows of its HTML when the table would
            # -- be split from that HTML. Avoid extracting row text for a tail the combiner may
            # -- discard. Reserve the requested overlap until the group is final. --
            self._reset_state("", overlap_reserve=self._opts.inter_chunk_overlap)
        elif self._overlap_reserve and not pre_chunk._text:
            # -- Nothing will be emitted, so the next group still needs room for the table. --
            self._reset_state("", overlap_reserve=self._overlap_reserve)
        else:
            self._reset_state(pre_chunk.overlap_tail, overlap_reserve=0)
        self._overlap_time_spans = pre_chunk.overlap_time_spans if self._overlap_prefix else ()
        yield pre_chunk

    def will_fit(self, element: Element) -> bool:
        """True when `element` can be added to this prechunk without violating its limits.

        There are several limits:
        - A `Table` element will never fit with any other element. It will only fit in an empty
          pre-chunk.
        - No element will fit in a pre-chunk that already contains a `Table` element.
        - A text-element will not fit in a pre-chunk that already exceeds the soft-max
          (aka. new_after_n_chars/new_after_n_tokens).
        - A text-element will not fit when together with the elements already present it would
          exceed the hard-max (aka. max_characters/max_tokens).
        """
        if self._opts.isolate_table:
            # -- a `Table` can only start a pre-chunk; it is never appended to a non-empty
            # -- pre-chunk --
            if _element_is_table_family(element):
                return len(self._elements) == 0

            # -- no non-table element may share a pre-chunk with a `Table` --
            if self._contains_table:
                return False

        # -- Do not turn adjacent tables into narrative under token overlap: doing so can
        # -- suppress their row text and the TableChunks needed for reconstruction. --
        if (
            self._opts.use_token_counting
            and self._opts.inter_chunk_overlap
            and self._contains_table
            and _element_is_table_family(element)
        ):
            return False

        # -- an empty pre-chunk will accept any element (including an oversized-element) --
        if len(self._elements) == 0:
            return True
        # -- a pre-chunk that already exceeds the soft-max is considered "full" --
        if self._text_length + self._overlap_reserve > self._opts.soft_max:
            return False
        # -- don't add an element if it would increase total size beyond the hard-max --
        # -- for token counting, compute what the new total would be --
        if self._opts.use_token_counting:
            new_text = self._opts.text_separator.join(
                self._text_segments + ([element.text] if element.text else [])
            )
            available = self._opts.hard_max - self._overlap_reserve
            if self._measure_token_text(new_text) > available:
                return False
            # A shorter (or absent) token prefix can make a table fit as narrative even
            # though its rows need the HTML splitter. Check either order before grouping.
            if self._opts.inter_chunk_overlap and not self._opts.isolate_table:
                table = element if isinstance(element, Table) else self._elements[0]
                if isinstance(table, Table) and (table is element or len(self._elements) == 1):
                    if (
                        self._pending_row_split is not None
                        and self._pending_row_split._table is table
                    ):
                        return False
                    if (chunker := _row_split_table(table, self._opts)) is not None:
                        self._pending_row_split = chunker
                        return False
            # -- Removing whitespace can increase the token count. Before accepting a group,
            # -- check that it fits as emitted with its original prefix, the fallback used by
            # -- `with_overlap_from`. An empty element cannot change an existing group's text.
            if not self._opts.inter_chunk_overlap or (not element.text and len(self._elements) > 1):
                return True
            group = PreChunk(
                [*self._elements, element],
                self._overlap_prefix,
                self._opts,
                source_document=self._source_document,
            )
            return group._text == new_text or self._opts.measure(group._text) <= available
        # -- for character counting, use the efficient incremental approach --
        return not self._remaining_space < len(element.text or "")

    @property
    def _remaining_space(self) -> int:
        """Maximum text-length of an element that can be added without exceeding maxlen."""
        # -- include length of trailing separator that will go before next element text --
        separators_len = self._separator_len * len(self._text_segments)
        return self._opts.hard_max - self._text_len - separators_len

    def _reset_state(self, overlap_prefix: str, overlap_reserve: int = 0) -> None:
        """Set working-state values back to "empty", ready to accumulate next pre-chunk."""
        self._measure_token_text.cache_clear()
        self._overlap_prefix = overlap_prefix
        self._overlap_reserve = overlap_reserve
        self._elements.clear()
        self._contains_table = False
        self._text_segments = [overlap_prefix] if overlap_prefix else []
        self._text_len = len(overlap_prefix)

    @property
    def _text_length(self) -> int:
        """Size of the text in this pre-chunk (in characters or tokens depending on mode).

        This value represents the chunk-size that would result if this pre-chunk was flushed in its
        current state. In particular, it does not include the length of a trailing separator (since
        that would only appear if an additional element was added).

        Not suitable for judging remaining space, use `.remaining_space` for that value.
        """
        # -- for token counting, compute the actual token count of the joined text --
        if self._opts.use_token_counting:
            if not self._text_segments:
                return 0
            text = self._opts.text_separator.join(self._text_segments)
            return self._measure_token_text(text)

        # -- for character counting, use the efficient incremental approach --
        # -- number of text separators present in joined text of elements. This includes only
        # -- separators *between* text segments, not one at the end. Note there are zero separators
        # -- for both 0 and 1 text-segments.
        n = len(self._text_segments)
        separator_count = n - 1 if n else 0
        return self._text_len + (separator_count * self._separator_len)


# ================================================================================================
# PRE-CHUNK
# ================================================================================================


class PreChunk:
    """Sequence of elements staged to form a single chunk.

    This object is purposely immutable.
    """

    def __init__(
        self,
        elements: Iterable[Element],
        overlap_prefix: str,
        opts: ChunkingOptions,
        *,
        source_document: int = 0,
        overlap_time_spans: tuple[_SegmentTimeSpan, ...] = (),
    ) -> None:
        self._elements = list(elements)
        self._overlap_prefix = overlap_prefix
        self._opts = opts
        self._table_prefixes: tuple[str, str] | None = None
        self._unprefixed_table: _TableChunker | None = None
        # -- ordinal, within the element stream, of the source document these elements came from --
        self._source_document = source_document
        self._overlap_time_spans = overlap_time_spans

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, PreChunk):
            return False
        return (
            self._overlap_prefix == other._overlap_prefix
            and self._elements == other._elements
            and self._overlap_time_spans == other._overlap_time_spans
        )

    def can_combine(self, pre_chunk: PreChunk) -> bool:
        """True when `pre_chunk` can be combined with this one without exceeding size limits."""
        if self._opts.isolate_table and _table_isolation_forbids_side_by_side_merge(
            self._elements, pre_chunk._elements
        ):
            return False
        # -- pre-chunks from different source documents, like an email and its attachment, are
        # -- never combined; the chunk's metadata would attribute both to the first document --
        if self._source_document != pre_chunk._source_document:
            return False
        token_overlap = self._opts.use_token_counting and self._opts.inter_chunk_overlap > 0
        if (
            token_overlap
            and _elements_contain_table_family(self._elements)
            and _elements_contain_table_family(pre_chunk._elements)
        ):
            return False
        # -- both thresholds below are expressed in the configured units, so the text has to be
        # -- sized in those units too; `measure()` is `len()` in character mode --
        if self._opts.measure(self._text) >= self._opts.combine_text_under_n_chars:
            return False
        # -- avoid duplicating length computations by doing a trial-combine which is just as
        # -- efficient and definitely more robust than hoping two different computations of combined
        # -- length continue to get the same answer as the code evolves. Only possible because
        # -- `.combine()` is non-mutating.
        combined_len = self._opts.measure(self.combine(pre_chunk)._text)

        if combined_len > self._opts.hard_max:
            return False

        # A semantic boundary (e.g. a Title after a table) can bypass the builder's
        # size check. Neither side may lose its HTML rows to a narrative merge.
        if token_overlap:
            return not (self._splits_html_rows or pre_chunk._splits_html_rows)
        return True

    @cached_property
    def _splits_html_rows(self) -> bool:
        """Whether this standalone table requires row splitting without an overlap prefix."""
        if not self._is_single_table:
            return False
        if self._unprefixed_table is None:
            table = self._elements[0]
            assert isinstance(table, Table)
            self._unprefixed_table = _row_split_table(table, self._opts)
        return self._unprefixed_table is not None

    def combine(self, other_pre_chunk: PreChunk) -> PreChunk:
        """Return new `PreChunk` that combines this and `other_pre_chunk`."""
        # -- combined pre-chunk gets the overlap-prefix of the first pre-chunk. The second overlap
        # -- is automatically incorporated at the end of the first chunk, where it originated.
        return PreChunk(
            self._elements + other_pre_chunk._elements,
            overlap_prefix=self._overlap_prefix,
            opts=self._opts,
            source_document=self._source_document,
            overlap_time_spans=self._overlap_time_spans,
        )

    def iter_chunks(
        self, *, carried_time_range: _SegmentTimeRange = _SegmentTimeRange()
    ) -> Iterator[CompositeElement | Table | TableChunk]:
        """Form this pre-chunk into one or more chunk elements maxlen or smaller.

        When the total size of the pre-chunk will fit in the chunking window, a single chunk it
        emitted. When this prechunk contains an oversized element (always isolated), it is split
        into two or more chunks that each fit the chunking window.
        """

        overlap_range = _SegmentTimeRange()
        spans = self._overlap_time_spans
        if self._table_prefixes is not None:
            table = self._table_chunker
            assert table is not None
            spans = self._table_spans[table._overlap_prefix]
        for span in spans:
            overlap_range = overlap_range.merge(span.time_range)
        prefix_dropped = False

        def on_prefix_dropped() -> None:
            """Discard only the time provenance of a prefix the splitter actually removed."""
            nonlocal prefix_dropped
            prefix_dropped = True

        for chunk in self._iter_chunks(on_prefix_dropped=on_prefix_dropped):
            supplemental_range = carried_time_range
            if not prefix_dropped:
                supplemental_range = supplemental_range.merge(overlap_range)
            time_range = _SegmentTimeRange.from_element(chunk).merge(supplemental_range)
            if time_range != _SegmentTimeRange.from_element(chunk):
                # -- skip_table_chunking may return the caller's original Table --
                chunk = copy.copy(chunk)
                chunk.metadata = copy.copy(chunk.metadata)
                chunk.metadata.segment_start_seconds = time_range.start
                chunk.metadata.segment_end_seconds = time_range.end
            yield chunk

    def _iter_chunks(
        self, *, on_prefix_dropped: Callable[[], None] | None = None
    ) -> Iterator[CompositeElement | Table | TableChunk]:
        """Generate chunks before adding overlap and textless-run time bounds."""
        # -- a one-table-only pre-chunk is handled specially, by `TablePreChunk`, mainly because
        # -- it may need to be split into multiple `TableChunk` elements and that operation is
        # -- quite specialized.
        if (table_chunker := self._table_chunker) is not None:
            if self._opts.skip_table_chunking:
                assert isinstance(self._elements[0], Table)
                table = self._elements[0]
                # -- chunking replaces the table's parent so `parent_id` can no longer resolve, like
                # -- `_TableChunker` drops it. Use a copy because this `Table` doesn't belong to us.
                if table.metadata.parent_id is not None:
                    table = copy.deepcopy(table)
                    table.metadata.parent_id = None
                yield table
            else:
                # The cached sizing decision is shared, but the callback belongs to this iterator.
                table_chunker = copy.copy(table_chunker)
                table_chunker._on_prefix_dropped = on_prefix_dropped
                yield from table_chunker.chunks()
        else:
            prefix_len = (
                len(self._overlap_prefix) + len(self._opts.text_separator)
                if self._overlap_prefix
                else 0
            )
            yield from _Chunker.iter_chunks(
                self._elements,
                self._text,
                self._opts,
                prefix_len,
                on_prefix_dropped=on_prefix_dropped,
            )

    @cached_property
    def overlap_tail(self) -> str:
        """The portion of this chunk's text to be repeated as a prefix in the next chunk.

        This value is the empty-string ("") when either the `.overlap` length option is `0` or
        `.overlap_all` is `False`. When there is a text value, it is stripped of both leading and
        trailing whitespace.

        Like the overlap the text-splitter adds at the split boundary of an oversized element, the
        tail is measured in the configured chunking units: `overlap` characters in character-based
        chunking, or about `overlap` tokens in token-based chunking. In token-based chunking the
        tail is drawn only from the text of this chunk's own elements, never from the overlap it
        received. A pre-chunk that emits nothing passes its unused prefix through unless
        isolation clears it.
        The token lookup measures whole-word suffixes without outer whitespace and
        returns an empty string if it finds none that fit. A phrase can fit even when its final
        word alone does not. A word starts after whitespace, or at a grapheme boundary in a
        supported script written without spaces (Chinese, Japanese, Thai and similar). For a
        standalone table the source is its own text, or the full row
        text when the table is split from HTML. The suffix can span more than one table chunk.
        """
        overlap = self._opts.inter_chunk_overlap
        if not overlap:
            return ""
        if self._opts.use_token_counting:
            if (table_chunker := self._table_chunker) is not None:
                text = table_chunker.overlap_text
            else:
                segments = self._iter_text_segments()
                if self._overlap_prefix:
                    # -- skip the overlap this chunk received --
                    next(segments, None)
                text = self._opts.text_separator.join(segments)
            if not text:
                # -- Both the builder and the by-title combiner need the last emitted tail. --
                return self._overlap_prefix
            return self._opts.split._get_token_overlap_tail(
                text, overlap, allow_partial_word=False
            ).strip()
        return self._text[-overlap:].strip()

    def with_overlap_from(self, preceding: PreChunk) -> PreChunk:
        """Use the preceding finalized pre-chunk as the source of inter-chunk overlap."""
        if self._opts.isolate_table and _table_isolation_forbids_side_by_side_merge(
            preceding._elements, self._elements
        ):
            prefix = ""
        else:
            prefix = preceding.overlap_tail
        spans = preceding.overlap_time_spans if prefix else ()
        if prefix == self._overlap_prefix and spans == self._overlap_time_spans:
            return self
        rebased = PreChunk(
            self._elements,
            prefix,
            self._opts,
            source_document=self._source_document,
            overlap_time_spans=spans,
        )
        # -- the builder grouped these elements against the prefix they already carry. A tail of
        # -- the combined chunk is sized from a longer text and can be a few tokens longer, which
        # -- would push the group over the window and split it mid-chunk. The prefix they carry is
        # -- the tail of their predecessor, which is inside the combined chunk, so it is still an
        # -- accurate (if shorter) overlap; keep it where the longer one would not fit. --
        if (
            self._opts.measure(rebased._text) > self._opts.hard_max
            and self._opts.measure(self._text) <= self._opts.hard_max
        ):
            if not self._is_single_table:
                return self
            rebased = PreChunk(
                self._elements,
                self._overlap_prefix,
                self._opts,
                source_document=self._source_document,
                overlap_time_spans=self._overlap_time_spans,
            )
        if self._is_single_table:
            # -- The choice above applies if the table combines with the next section as
            # -- narrative. Keep both candidates until we know it will stand alone. --
            rebased._unprefixed_table = self._unprefixed_table
            rebased._table_prefixes = (prefix, self._overlap_prefix)
            rebased._table_spans = {self._overlap_prefix: self._overlap_time_spans, prefix: spans}
        return rebased

    @property
    def _is_single_table(self) -> bool:
        """Whether this pre-chunk would be emitted by the table chunker on its own."""
        return len(self._elements) == 1 and isinstance(self._elements[0], Table)

    @cached_property
    def _table_chunker(self) -> _TableChunker | None:
        """The chunker for this pre-chunk's table, when the pre-chunk is a single `Table`."""
        if not self._is_single_table:
            return None
        table = self._elements[0]
        assert isinstance(table, Table)

        def chunker_for(prefix: str) -> _TableChunker:
            if not prefix and self._unprefixed_table is not None:
                return self._unprefixed_table
            return _TableChunker(table, prefix, self._opts, html_source=self._unprefixed_table)

        if self._table_prefixes is None:
            return chunker_for(self._overlap_prefix)
        # -- A standalone table uses one newline and retains interior whitespace. Compare
        # -- prefixes on that text before the table chunker drops an oversized prefix. --
        prefix, fallback = self._table_prefixes
        proposed = chunker_for(prefix)
        if proposed.prefixed_text_size > self._opts.hard_max:
            original = chunker_for(fallback)
            if original.prefixed_text_size <= self._opts.hard_max:
                return original
        return proposed

    @property
    def last_page_number(self) -> int | None:
        """Last explicit `page_number` among elements in this pre-chunk, if any."""
        for e in reversed(self._elements):
            if isinstance(e, _MetadataOnlyImage):
                page_numbers = e.field_values.get("page_number")
                if page_numbers:
                    return cast("int", page_numbers[-1])
            elif e.metadata.page_number is not None:
                return e.metadata.page_number
        return None

    @property
    def elements(self) -> tuple[Element, ...]:
        """The elements staged in this pre-chunk, in document order."""
        return tuple(self._elements)

    @property
    def source_document(self) -> int:
        """Ordinal, within the element stream, of the source document of this pre-chunk."""
        return self._source_document

    @cached_property
    def segment_time_range(self) -> _SegmentTimeRange:
        """Bounds of this pre-chunk's own elements, excluding its synthetic overlap prefix."""
        time_range = _SegmentTimeRange()
        for element in self._elements:
            time_range = time_range.merge(_SegmentTimeRange.from_element(element))
        return time_range

    @cached_property
    def overlap_time_spans(self) -> tuple[_SegmentTimeSpan, ...]:
        """Time provenance clipped to the actual overlap tail, relative to that tail."""
        if not self.overlap_tail:
            return ()
        if self._opts.use_token_counting and self._is_single_table:
            # HTML row text need not be a substring of the table's extracted text.
            if not (self._elements[0].text or "").strip():
                return self._overlap_time_spans
            if self.segment_time_range == _SegmentTimeRange():
                return ()
            return (_SegmentTimeSpan(0, len(self.overlap_tail), self.segment_time_range),)
        # Token tails can cover many more characters than the requested token count.
        start = len(self._text.rstrip()) - len(self.overlap_tail)
        end = start + len(self.overlap_tail)
        spans = list(self._overlap_time_spans)
        offset = len(self._overlap_prefix)
        for text, element in self._iter_element_text_segments():
            if offset:
                offset += len(self._opts.text_separator)
            time_range = _SegmentTimeRange.from_element(element)
            if time_range != _SegmentTimeRange():
                spans.append(_SegmentTimeSpan(offset, offset + len(text), time_range))
            offset += len(text)
        return tuple(
            _SegmentTimeSpan(
                max(span.start, start) - start, min(span.end, end) - start, span.time_range
            )
            for span in spans
            if span.start < end and span.end > start
        )

    def _iter_element_text_segments(self) -> Iterator[tuple[str, Element]]:
        """Generate normalized text and its source, retaining CodeSnippet whitespace."""
        for element in self._elements:
            if not element.text:
                continue
            text = (
                element.text
                if isinstance(element, CodeSnippet)
                else " ".join(element.text.strip().split())
            )
            if text:
                yield text, element

    def _iter_text_segments(self) -> Iterator[str]:
        """Generate overlap text and each non-empty element text segment in order."""
        if self._overlap_prefix:
            yield self._overlap_prefix
        for text, _ in self._iter_element_text_segments():
            yield text

    @cached_property
    def _text(self) -> str:
        """The concatenated text of all elements in this pre-chunk, including any overlap.

        Whitespace is normalized to a single space. The text of each element is separated from
        that of the next by a blank line ("\n\n").
        """
        return self._opts.text_separator.join(self._iter_text_segments())


# ================================================================================================
# CHUNKING HELPER/SPLITTERS
# ================================================================================================


def _iter_pre_chunk_outputs(
    pre_chunks: Iterable[PreChunk],
    *,
    on_empty: Callable[[Element], Element] | None = None,
) -> Iterator[Element]:
    """Carry time bounds forward unless the pre-chunk emits a chunk or returns its originals."""
    pending = _SegmentTimeRange()
    source_document = None
    for pre_chunk in pre_chunks:
        # -- a textless run never lends its time bounds to the next source document --
        if pre_chunk._source_document != source_document:
            pending = _SegmentTimeRange()
            source_document = pre_chunk._source_document
        emitted = False
        for chunk in pre_chunk.iter_chunks(carried_time_range=pending):
            emitted = True
            yield chunk
            del chunk
        if not emitted and on_empty is not None:
            # -- Returned originals carry their own timestamps. --
            yield from map(on_empty, pre_chunk._elements)
            emitted = True
        pending = _SegmentTimeRange() if emitted else pending.merge(pre_chunk.segment_time_range)
        # -- keep only scalar bounds, releasing source elements before filling the next pre-chunk --
        del pre_chunk


def _payload_size(element: Element) -> int:
    """Characters of text, HTML and image data `element` adds to `.metadata.orig_elements`."""
    metadata = element.metadata
    return (
        len(element.text or "")
        + len(metadata.text_as_html or "")
        + len(metadata.image_base64 or "")
    )


def _warn_orig_elements_omitted(size: int) -> None:
    logger.warning(
        "Omitting .metadata.orig_elements from chunks split from an element of %d characters,"
        " because each chunk would carry its own copy of the whole element.",
        size,
    )


class _Chunker:
    """Forms chunks from a pre-chunk other than one containing only a `Table`.

    Produces zero-or-more `CompositeElement` objects.
    """

    def __init__(
        self,
        elements: Iterable[Element],
        text: str,
        opts: ChunkingOptions,
        prefix_len: int = 0,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
    ) -> None:
        self._elements = list(elements)
        self._text = text
        self._opts = opts
        self._prefix_len = prefix_len
        self._on_prefix_dropped = on_prefix_dropped
        self._omit_orig_elements = False

    @classmethod
    def iter_chunks(
        cls,
        elements: Iterable[Element],
        text: str,
        opts: ChunkingOptions,
        prefix_len: int = 0,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
    ) -> Iterator[CompositeElement]:
        """Form zero or more chunks from `elements`.

        One `CompositeElement` is produced when all `elements` will fit. Otherwise there is a
        single `Text`-subtype element and chunks are formed by splitting.
        """
        return cls(
            elements, text, opts, prefix_len, on_prefix_dropped=on_prefix_dropped
        )._iter_chunks()

    def _iter_chunks(self) -> Iterator[CompositeElement]:
        """Form zero or more chunks from `elements`."""
        # -- a pre-chunk containing no text of its own (maybe only a PageBreak element, even when
        # -- carrying an overlap prefix from the preceding chunk) does not generate any chunks.
        if not self._text or len(self._text) <= self._prefix_len:
            return

        # -- `split()` is the text-splitting function used to split an oversized element --
        is_code = any(isinstance(e, CodeSnippet) for e in self._elements)
        split = self._opts.split if is_code else self._opts.split_prose

        # -- emit first chunk --
        has_prefix = bool(self._prefix_len)

        def on_prefix_dropped() -> None:
            """Use the emitted token prefix for both page bounds and time provenance."""
            nonlocal has_prefix
            if self._opts.use_token_counting:
                has_prefix = False
            if self._on_prefix_dropped is not None:
                self._on_prefix_dropped()

        if self._prefix_len:
            s, remainder = split(self._text, self._prefix_len, on_prefix_dropped=on_prefix_dropped)
        else:
            s, remainder = split(self._text)
        # -- Leading code indentation can fill a whole window, with or without overlap.
        # -- Keep first-chunk metadata for the first fragment actually emitted.
        while not s and remainder:
            s, remainder = split(remainder)
        if not s:
            return
        # -- each chunk split from a very large element would repeat it in `.orig_elements` --
        if remainder and self._opts.include_orig_elements and len(self._elements) == 1:
            size = _payload_size(self._elements[0])
            if size > SPLIT_ORIG_ELEMENTS_MAX_CHARS:
                _warn_orig_elements_omitted(size)
                self._omit_orig_elements = True
        metadata = self._chunk_metadata()
        if not self._opts.multipage_sections and not remainder and not has_prefix:
            metadata.coordinates = self._single_page_coordinates(metadata)
        yield CompositeElement(text=s, metadata=metadata)

        # -- an oversized pre-chunk will have a remainder, split that up into additional chunks.
        # -- Note these get continuation_metadata which includes is_continuation=True.
        while remainder:
            s, remainder = split(remainder)
            yield CompositeElement(text=s, metadata=self._continuation_metadata())

    def _single_page_coordinates(
        self, chunk_metadata: ElementMetadata
    ) -> CoordinatesMetadata | None:
        """Enclose all contributing text on the chunk's page in its original coordinate system."""
        if chunk_metadata.page_number is None:
            return None

        system = None
        points: list[Point] = []
        for element in self._elements:
            if not element.text.strip():  # Page breaks, for example, contribute no text.
                continue

            metadata = element.metadata
            coords = metadata.coordinates
            if (
                metadata.page_number != chunk_metadata.page_number
                or metadata.filename != chunk_metadata.filename
                or metadata.file_directory != chunk_metadata.file_directory
                or metadata.attached_to_filename != chunk_metadata.attached_to_filename
                or metadata.url != chunk_metadata.url
                or metadata.data_source != chunk_metadata.data_source
                or coords is None
                or not coords.points
                or coords.system is None
            ):
                return None
            if system is None:
                system = coords.system
            elif coords.system != system:
                return None
            points.extend(coords.points)

        if system is None:
            return None
        try:
            if not all(math.isfinite(x) and math.isfinite(y) for x, y in points):
                return None
        except (TypeError, ValueError, OverflowError):
            # Serialized metadata may contain incomplete or nonnumeric points.
            return None
        xs, ys = zip(*points)
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)
        if system.orientation is Orientation.CARTESIAN:
            top, bottom = bottom, top
        return CoordinatesMetadata(
            points=((left, top), (left, bottom), (right, bottom), (right, top)),
            system=copy.copy(system),
        )

    @cached_property
    def _all_metadata_values(self) -> dict[str, list[Any]]:
        """Collection of all populated metadata values across elements.

        The resulting dict has one key for each `ElementMetadata` field that had a non-None value in
        at least one of the elements in this pre-chunk. The value of that key is a list of all those
        populated values, in element order, for example:

            {
                "filename": ["sample.docx", "sample.docx"],
                "languages": [["lat"], ["lat", "eng"]]
                ...
            }

        This preprocessing step provides the input for a specified consolidation strategy that will
        resolve the list of values for each field to a single consolidated value.
        """

        def iter_populated_fields(metadata: ElementMetadata) -> Iterator[tuple[str, Any]]:
            """(field_name, value) pair for each non-None field in single `ElementMetadata`."""
            return (
                (field_name, value)
                for field_name, value in metadata.known_fields.items()
                if value is not None
            )

        field_values: DefaultDict[str, list[Any]] = collections.defaultdict(list)

        # -- collect all non-None field values in a list for each field, in element-order --
        for e in self._elements:
            # -- A page-break only marks the end of a page, and a partitioner like
            # -- `partition_pptx()` gives it the number of the page it ends. It has no content,
            # -- so it must not supply metadata, like the first `page_number`, to the chunk. When
            # -- it opens a pre-chunk, for example after a table that is isolated in its own
            # -- chunk, the chunk would otherwise be labeled with the page before its text.
            if isinstance(e, PageBreak):
                continue
            if isinstance(e, _MetadataOnlyImage):
                for field_name, values in e.field_values.items():
                    field_values[field_name].extend(values)
                continue
            for field_name, value in iter_populated_fields(e.metadata):
                field_values[field_name].append(value)

        return dict(field_values)

    @cached_property
    def _consolidated_metadata(self) -> ElementMetadata:
        """Metadata applicable to this pre-chunk as a single chunk.

        Formed by applying consolidation rules to all metadata fields across the elements of this
        pre-chunk.

        For the sake of consistency, the same rules are applied (for example, for dropping values)
        to a single-element pre-chunk too, even though metadata for such a pre-chunk is already
        "consolidated".
        """
        consolidated_metadata = ElementMetadata(**self._meta_kwargs)
        if self._opts.include_orig_elements and not self._omit_orig_elements:
            consolidated_metadata.orig_elements = self._orig_elements
        return consolidated_metadata

    def _continuation_metadata(self) -> ElementMetadata:
        """Fresh metadata for one second-or-later text-split chunk of the pre-chunk.

        The same metadata as the first text-split chunk but includes `.is_continuation = True`.
        Unused for non-oversized pre-chunks since those are not subject to text-splitting.

        A new object is produced on each call (not cached) because each continuation chunk needs
        its own copy: `enrichment_origins` is a mutable dict-of-lists that a downstream additive
        enrichment may mutate in place, and a shared object would let one chunk's mutation leak
        into its siblings.
        """
        continuation_metadata = self._chunk_metadata()
        continuation_metadata.is_continuation = True
        return continuation_metadata

    def _chunk_metadata(self) -> ElementMetadata:
        """Fresh metadata for one text-split chunk of the pre-chunk."""
        # -- each chunk owns its mutable metadata, including lists and nested data-source
        # -- fields. Keep original-element references shared instead of copying the source
        # -- document once for every text split.
        metadata = copy.copy(self._consolidated_metadata)
        for field_name, value in metadata.fields.items():
            if field_name == "orig_elements":
                continue
            if isinstance(value, DataSourceMetadata):
                copied = copy.copy(value)
                copied.__dict__.update(DataSourceMetadata.to_dict(value))
                value = copied
            else:
                value = copy.deepcopy(value)
            setattr(metadata, field_name, value)
        return metadata

    @cached_property
    def _meta_kwargs(self) -> dict[str, Any]:
        """The consolidated metadata values as a dict suitable for constructing ElementMetadata.

        This is where consolidation strategies are actually applied. The output is suitable for use
        in constructing an `ElementMetadata` object like `ElementMetadata(**self._meta_kwargs)`.
        """
        CS = ConsolidationStrategy
        field_consolidation_strategies = ConsolidationStrategy.field_consolidation_strategies()

        def iter_kwarg_pairs() -> Iterator[tuple[str, Any]]:
            """Generate (field-name, value) pairs for each field in consolidated metadata."""
            for field_name, values in self._all_metadata_values.items():
                strategy = field_consolidation_strategies.get(field_name)
                if strategy is CS.FIRST:
                    yield field_name, values[0]
                elif strategy is CS.MIN:
                    yield field_name, min(values)
                elif strategy is CS.MAX:
                    yield field_name, max(values)
                # -- concatenate lists from each element that had one, in order --
                elif strategy is CS.LIST_CONCATENATE:
                    yield field_name, sum(values, cast("list[Any]", []))
                # -- union lists from each element, preserving order of appearance --
                elif strategy is CS.LIST_UNIQUE:
                    # -- Python 3.7+ maintains dict insertion order --
                    ordered_unique_keys = {key: None for val_list in values for key in val_list}
                    yield field_name, list(ordered_unique_keys.keys())
                elif strategy is CS.STRING_CONCATENATE:
                    yield field_name, " ".join(val.strip() for val in values)
                # -- merge dict-of-list values: union keys, per key concatenate then dedupe
                # -- records, preserving first-seen order --
                elif strategy is CS.DICT_LIST_UNIQUE:
                    merged: dict[str, list[Any]] = {}
                    for value in values:
                        for key, records in value.items():
                            seen = merged.setdefault(key, [])
                            seen_ids = {tuple(sorted(r.items())) for r in seen}
                            for record in records:
                                record_id = tuple(sorted(record.items()))
                                if record_id not in seen_ids:
                                    seen_ids.add(record_id)
                                    seen.append(record)
                    yield field_name, merged
                elif strategy is CS.DROP:
                    continue
                else:  # pragma: no cover
                    # -- not likely to hit this since we have a test in `text_elements.py` that
                    # -- ensures every ElementMetadata fields has an assigned strategy.
                    raise NotImplementedError(
                        f"metadata field {repr(field_name)} has no defined consolidation strategy"
                    )

        return dict(iter_kwarg_pairs())

    @cached_property
    def _orig_elements(self) -> list[Element]:
        """The `.metadata.orig_elements` value for chunks formed from this pre-chunk."""

        def iter_orig_elements():
            for e in self._elements:
                if e.metadata.orig_elements is None:
                    yield e
                    continue
                # Detach the metadata so dropping nested ancestry preserves the caller's chunk.
                orig_element = copy.copy(e)
                orig_element.metadata = copy.copy(e.metadata)
                orig_element.metadata.orig_elements = None
                yield orig_element

        return list(iter_orig_elements())


def _row_split_table(table: Table, opts: ChunkingOptions) -> _TableChunker | None:
    """Return the unprefixed chunker only for a nonblank table that splits by HTML rows."""
    if not table.metadata.text_as_html or not (table.text or "").strip():
        return None
    chunker = _TableChunker(table, "", opts)
    return chunker if chunker.splits_html_rows else None


class _TableChunker:
    """Responsible for forming chunks, especially splits, from a single-table pre-chunk.

    Table splitting is specialized because we recursively split on an even row, cell, text
    boundary. This object encapsulate those details.
    """

    def __init__(
        self,
        table: Table,
        overlap_prefix: str,
        opts: ChunkingOptions,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
        html_source: _TableChunker | None = None,
    ) -> None:
        # Prefixes change text sizing, but the parsed HTML and its size are shared.
        self._html_source = html_source
        self._table = table
        self._overlap_prefix = overlap_prefix
        self._opts = opts
        self._on_prefix_dropped = on_prefix_dropped

    @classmethod
    def iter_chunks(
        cls,
        table: Table,
        overlap_prefix: str,
        opts: ChunkingOptions,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
    ) -> Iterator[Table | TableChunk]:
        """Split this pre-chunk into `Table` or `TableChunk` objects maxlen or smaller."""
        return cls(table, overlap_prefix, opts, on_prefix_dropped=on_prefix_dropped).chunks()

    def chunks(self) -> Iterator[Table | TableChunk]:
        """Split this pre-chunk into `Table` or `TableChunk` objects maxlen or smaller."""
        # -- A table with no non-whitespace text produces no chunks --
        if not self._table_text:
            return

        # -- only text-split a table when it's longer than the chunking window --
        maxlen = self._opts.hard_max
        text, text_size = self._sized_text
        html_size = self._html_size

        if text_size <= maxlen and html_size <= maxlen:
            if (
                self._on_prefix_dropped
                and self._overlap_prefix
                and text_size != self.prefixed_text_size
            ):
                self._on_prefix_dropped()
            # -- use the compactified html for .text_as_html, even though we're not splitting --
            metadata = self._metadata
            metadata.text_as_html = self._html or None
            # -- note an overlap-prefix that was kept is prepended to the table text --
            yield Table(text=text, metadata=metadata)
            return

        if not self.splits_html_rows:
            yield from self._iter_text_only_table_chunks()
            return

        # -- otherwise, form splits with "synchronized" text and html --
        yield from self._iter_text_and_html_table_chunks()

    @cached_property
    def prefixed_text_size(self) -> int:
        """Size of the table text including its proposed prefix, before any fallback."""
        return self._opts.measure(self._text_with_overlap)

    @cached_property
    def _sized_text(self) -> tuple[str, int]:
        """The table text to be chunked and its size, in configured chunking units.

        The overlap-prefix is synthetic. A table that fits the window on its own is not sent down
        a split path, where it would become `TableChunk` objects, only because of that prefix; the
        prefix is dropped instead.
        """
        text = self._text_with_overlap
        text_size = self.prefixed_text_size
        maxlen = self._opts.hard_max

        if self._opts.use_token_counting and self._overlap_prefix and text_size > maxlen:
            own_text = self._own_text
            own_size = self._opts.measure(own_text)
            if own_size <= maxlen and self._html_size <= maxlen:
                text, text_size = own_text, own_size

        return text, text_size

    @cached_property
    def _html_size(self) -> int:
        """Size of the compactified HTML for this table, `0` when it has none."""
        if self._html_source is not None:
            return self._html_source._html_size
        return self._opts.measure(self._html) if self._html else 0

    @cached_property
    def splits_html_rows(self) -> bool:
        """Whether this table is split by its HTML rows (rather than emitted whole or text-only).

        The text of the `TableChunk` objects formed on that path is derived from the HTML, not
        from the table's own `.text`. Every other path emits the table's own text: a table that
        fits the window is emitted as one `Table`, and the fallbacks below form text-only chunks.
        """
        maxlen = self._opts.hard_max
        _, text_size = self._sized_text
        if text_size <= maxlen and self._html_size <= maxlen:
            return False

        # -- When there's no HTML, split it like a normal element. Also fall back to text-only
        # -- chunks when `max_characters` is less than 50 (or in token mode, less than 15 tokens).
        # -- `.text_as_html` metadata is impractical for a chunking window that small because the
        # -- 33 characters of HTML overhead for each chunk would produce many very small chunks.
        min_html_threshold = 15 if self._opts.use_token_counting else 50
        if not self._html or self._opts.hard_max < min_html_threshold:
            return False

        # A merged PowerPoint cell can cover text that has no visible HTML cell.
        # Splitting that table by HTML rows would discard part of its extracted text.
        return not (
            self._table.metadata.filetype in (FileType.PPT.mime_type, FileType.PPTX.mime_type)
            and self._html_table is not None
            and " ".join(self._html_table.text.split()) != self._table_text
        )

    @cached_property
    def overlap_text(self) -> str:
        """The table's text as emitted: its own text, or the row-cell text when split from HTML."""
        if not self._own_text or not self.splits_html_rows:
            return self._own_text
        html_table = self._html_table
        assert html_table is not None
        # -- HTML-split chunks are formed from rows and their cells. Text elsewhere in the table,
        # -- such as a caption or bare text in a table having no rows, is not emitted on this path.
        row_text = " ".join(
            text for row in html_table.iter_rows() for text in row.iter_cell_texts()
        )
        # -- a table whose HTML has no cell text is chunked from its own text instead (see
        # -- `._iter_text_and_html_table_chunks`), so its overlap is drawn from that text --
        if not row_text.strip():
            return self._own_text
        return row_text

    @cached_property
    def _html(self) -> str:
        """The compactified HTML for this table when it has text-as-HTML.

        The empty string when table-structure has not been captured, perhaps because
        `infer_table_structure` was set `False` in the partitioning call.
        """
        if not (html_table := self._html_table):
            return ""

        return html_table.html

    @cached_property
    def _html_table(self) -> HtmlTable | None:
        """The `lxml` HTML element object for this table.

        `None` when the `Table` element has no `.metadata.text_as_html`.
        """
        if self._html_source is not None:
            return self._html_source._html_table
        if (text_as_html := self._table.metadata.text_as_html) is None:
            return None

        text_as_html = text_as_html.strip()
        if not text_as_html:  # pragma: no cover
            return None

        try:
            return HtmlTable.from_html_text(text_as_html)
        except (ParserError, ValueError):
            logger.warning(
                "Could not parse text_as_html for table element; skipping HTML-based chunking."
                " text_as_html: %s",
                text_as_html[:100] + "..." if len(text_as_html) > 100 else text_as_html,
            )
            return None

    @cached_property
    def _leading_header_row_count(self) -> int:
        """Number of contiguous leading rows that should be treated as table headers."""
        html_table = self._html_table
        if html_table is None:
            return 0

        count = 0
        for row in html_table.iter_rows():
            if not row.is_header:
                break
            count += 1
        return count

    def _iter_text_and_html_table_chunks(self) -> Iterator[TableChunk]:
        """Split table into chunks where HTML corresponds exactly to text.

        `.metadata.text_as_html` for each chunk is a parsable `<table>` HTML fragment.
        """
        if (html_table := self._html_table) is None:  # pragma: no cover
            raise ValueError("this method is undefined for a table having no .text_as_html")

        header_row_count = self._leading_header_row_count if self._opts.repeat_table_headers else 0
        splitter = _HtmlTableSplitter(
            html_table,
            self._opts,
            header_row_count=header_row_count,
        )
        subtables = splitter._iter_subtables()
        # -- every split is skipped as blank when the HTML has none of the table's text; chunk the
        # -- text alone rather than drop the table --
        if (first_subtable := next(subtables, None)) is None:
            yield from self._iter_text_only_table_chunks()
            return
        if self._opts.use_token_counting and self._overlap_prefix and self._on_prefix_dropped:
            self._on_prefix_dropped()
        yield from self._make_table_chunks(
            itertools.chain((first_subtable,), subtables),
            num_carried_over_header_rows=splitter.carried_over_header_row_count,
        )

    def _iter_text_only_table_chunks(self) -> Iterator[TableChunk]:
        """Split oversized text-only table (no text-as-html) into chunks.

        `.metadata.text_as_html` is optional, not included when `infer_table_structure` is
        `False`.
        """

        def _iter_text_splits() -> Iterator[tuple[str, None]]:
            text_remainder = self._text_with_overlap
            split = self._opts.split
            prefix_len = len(self._overlap_prefix) + 1 if self._overlap_prefix else 0
            while text_remainder:
                # -- split off the next chunk-worth of characters into a TableChunk --
                if prefix_len:
                    chunk_text, text_remainder = split(
                        text_remainder, prefix_len, on_prefix_dropped=self._on_prefix_dropped
                    )
                else:
                    chunk_text, text_remainder = split(text_remainder)
                prefix_len = 0
                yield chunk_text, None

        yield from self._make_table_chunks(_iter_text_splits())

    def _make_table_chunks(
        self,
        text_html_pairs: Iterator[tuple[str, str | None]],
        num_carried_over_header_rows: int = 0,
    ) -> Iterator[TableChunk]:
        """Form `TableChunk` objects from (text, html) pairs.

        Handles `is_continuation` and chunk sequencing metadata (`table_id`, `chunk_index`)
        so the original table can be reconstructed from its chunks. Carries
        `num_carried_over_header_rows` so synthetic repeated header rows can be removed.
        """
        table_id = str(uuid.uuid4())
        carried_header_row_count = max(0, num_carried_over_header_rows)
        # -- each chunk split from a very large table would repeat it in `.orig_elements`; look
        # -- ahead one pair because some split paths still produce a single chunk.
        text_html_pairs = iter(text_html_pairs)
        first_pairs = list(itertools.islice(text_html_pairs, 2))
        size = _payload_size(self._table)
        omit_orig_elements = (
            len(first_pairs) > 1
            and self._opts.include_orig_elements
            and size > SPLIT_ORIG_ELEMENTS_MAX_CHARS
        )
        if omit_orig_elements:
            _warn_orig_elements_omitted(size)

        for chunk_index, (text, html) in enumerate(itertools.chain(first_pairs, text_html_pairs)):
            metadata = self._metadata
            if omit_orig_elements:
                metadata.orig_elements = None
            if html is not None:
                metadata.text_as_html = html
            else:
                metadata.text_as_html = None
            # -- second and later chunks get `.metadata.is_continuation = True` --
            metadata.is_continuation = (chunk_index > 0) or None
            metadata.num_carried_over_header_rows = (
                carried_header_row_count if chunk_index > 0 else 0
            )

            chunk = TableChunk(text=text, metadata=metadata)
            chunk.metadata.table_id = table_id
            chunk.metadata.chunk_index = chunk_index
            yield chunk

    @property
    def _metadata(self) -> ElementMetadata:
        """The base `.metadata` value for chunks formed from this pre-chunk.

        The term "base" here means that other metadata fields will be added, depending on the
        chunk. In particular, `.metadata.text_as_html` will be different for each text-split chunk
        and `.metadata.is_continuation` must be added for second-and-later text-split chunks.

        Note this is a fresh copy of the metadata on each call since it will need to be mutated
        differently for each chunk formed from this pre-chunk.
        """
        CS = ConsolidationStrategy
        metadata = copy.deepcopy(self._table.metadata)

        # -- drop metadata fields not appropriate for chunks, in particular
        # -- parent_id's will not reliably point to an existing element
        drop_field_names = [
            field_name
            for field_name, strategy in CS.field_consolidation_strategies().items()
            if strategy is CS.DROP
        ]
        for field_name in drop_field_names:
            setattr(metadata, field_name, None)

        if self._opts.include_orig_elements:
            metadata.orig_elements = self._orig_elements
        return metadata

    @cached_property
    def _orig_elements(self) -> list[Element]:
        """The `.metadata.orig_elements` value for chunks formed from this pre-chunk.

        Note this is not just the `Table` element, it must be adjusted to strip out any
        `.metadata.orig_elements` value it may have when it is itself a chunk and not a direct
        product of partitioning.
        """
        # -- make a copy because we're going to mutate the `Table` element and it doesn't belong to
        # -- us (the user may have downstream purposes for it).
        orig_table = copy.deepcopy(self._table)
        # -- prevent recursive .orig_elements when `Table` element is a chunk --
        orig_table.metadata.orig_elements = None
        return [orig_table]

    @cached_property
    def _table_text(self) -> str:
        """The text in this table, not including any overlap-prefix or extra whitespace."""
        if not self._table.text:
            return ""
        return " ".join(self._table.text.split())

    @cached_property
    def _own_text(self) -> str:
        """The table's text without the synthetic prefix, preserving interior whitespace."""
        return (self._table.text or "").strip()

    @cached_property
    def _text_with_overlap(self) -> str:
        """The text for this chunk, including the overlap-prefix when present."""
        overlap_prefix = self._overlap_prefix
        table_text = self._own_text
        # -- use row-separator between overlap and table-text --
        return overlap_prefix + "\n" + table_text if overlap_prefix else table_text


# ================================================================================================
# HTML SPLITTERS
# ================================================================================================


class _OpenSpan(NamedTuple):
    """A `rowspan` still active at some row past the one that declared it."""

    col: int
    colspan: int
    text: str
    reach_idx: int
    """Last row-index (relative to the containing rowspan-bound group) this span still covers."""


class _GapNode:
    """An AVL node augmented with the widest free interval in its subtree."""

    __slots__ = ("start", "end", "left", "right", "height", "max_width")

    def __init__(self, start: int, end: int | None) -> None:
        self.start = start
        self.end = end
        self.left: _GapNode | None = None
        self.right: _GapNode | None = None
        self.height = 1
        self.max_width: int | None = None if end is None else end - start


class _GapIndex:
    """Ordered free intervals supporting earliest width-fitting lookup in logarithmic time."""

    def __init__(self) -> None:
        self.root: _GapNode | None = None

    @staticmethod
    def _height(node: _GapNode | None) -> int:
        return node.height if node else 0

    @classmethod
    def _pull(cls, node: _GapNode) -> None:
        node.height = 1 + max(cls._height(node.left), cls._height(node.right))
        widths = [
            None if node.end is None else node.end - node.start,
            node.left.max_width if node.left else 0,
            node.right.max_width if node.right else 0,
        ]
        node.max_width = (
            None if None in widths else max(width for width in widths if width is not None)
        )

    @classmethod
    def _rotate_left(cls, node: _GapNode) -> _GapNode:
        pivot = node.right
        assert pivot is not None
        node.right = pivot.left
        pivot.left = node
        cls._pull(node)
        cls._pull(pivot)
        return pivot

    @classmethod
    def _rotate_right(cls, node: _GapNode) -> _GapNode:
        pivot = node.left
        assert pivot is not None
        node.left = pivot.right
        pivot.right = node
        cls._pull(node)
        cls._pull(pivot)
        return pivot

    @classmethod
    def _balance(cls, node: _GapNode) -> _GapNode:
        cls._pull(node)
        skew = cls._height(node.left) - cls._height(node.right)
        if skew > 1:
            assert node.left is not None
            if cls._height(node.left.left) < cls._height(node.left.right):
                node.left = cls._rotate_left(node.left)
            return cls._rotate_right(node)
        if skew < -1:
            assert node.right is not None
            if cls._height(node.right.right) < cls._height(node.right.left):
                node.right = cls._rotate_right(node.right)
            return cls._rotate_left(node)
        return node

    @classmethod
    def _insert(cls, node: _GapNode | None, start: int, end: int | None) -> _GapNode:
        if node is None:
            return _GapNode(start, end)
        if start < node.start:
            node.left = cls._insert(node.left, start, end)
        elif start > node.start:
            node.right = cls._insert(node.right, start, end)
        else:
            node.end = end
        return cls._balance(node)

    @classmethod
    def _delete(cls, node: _GapNode | None, start: int) -> _GapNode | None:
        assert node is not None
        if start < node.start:
            node.left = cls._delete(node.left, start)
        elif start > node.start:
            node.right = cls._delete(node.right, start)
        elif node.left is None:
            return node.right
        elif node.right is None:
            return node.left
        else:
            successor = node.right
            while successor.left is not None:
                successor = successor.left
            node.start, node.end = successor.start, successor.end
            node.right = cls._delete(node.right, successor.start)
        return cls._balance(node)

    @classmethod
    def _first_fit(cls, node: _GapNode | None, cursor: int, width: int) -> int | None:
        if node is None or (node.max_width is not None and node.max_width < width):
            return None
        if node.start >= cursor:
            left = cls._first_fit(node.left, cursor, width)
            if left is not None:
                return left
        col = max(cursor, node.start)
        if node.end is None or col + width <= node.end:
            return node.start
        return cls._first_fit(node.right, cursor, width)

    def insert(self, start: int, end: int | None) -> None:
        self.root = self._insert(self.root, start, end)

    def delete(self, start: int) -> None:
        self.root = self._delete(self.root, start)

    def first_fit(self, cursor: int, width: int) -> int | None:
        return self._first_fit(self.root, cursor, width)

    def trailing_gap_start(self) -> int:
        """Right edge of occupied columns, found along the AVL right spine."""
        node = self.root
        assert node is not None
        while node.right is not None:
            node = node.right
        assert node.end is None
        return node.start

    def covering_or_next(self, cursor: int) -> tuple[int, int] | None:
        """Find the first finite interval ending after cursor."""
        node = self.root
        match: _GapNode | None = None
        while node is not None:
            if node.end is not None and node.end <= cursor:
                node = node.right
            else:
                match = node
                node = node.left
        if match is None:
            return None
        assert match.end is not None
        return match.start, match.end


class _ActiveSpanLedger:
    """Sparse source-row span geometry with expiry events and indexed free-column gaps.

    Gaps are maximal half-open column intervals; `None` is the unbounded right edge. An
    augmented AVL tree finds the first gap wide enough for a cell, while boundary dictionaries
    let an expired span join its immediate gaps without visiting other live spans.
    """

    def __init__(self) -> None:
        self.spans: dict[int, _OpenSpan] = {}
        self.text_spans: dict[int, _OpenSpan] = {}
        self.text_runs: dict[int, int] = {}
        self.text_runs_by_end: dict[int, int] = {}
        self.text_run_index = _GapIndex()
        self.reach_counts: dict[int, int] = {}
        self.text_len = 0
        self.text_count = 0
        self.text_version = 0
        self.expiry: list[tuple[int, int]] = []
        self.gaps: dict[int, int | None] = {0: None}
        self.gaps_by_end: dict[int, int] = {}
        self.gap_index = _GapIndex()
        self.gap_index.insert(0, None)

    def expire(self, row_idx: int) -> list[int]:
        """Remove expired spans and return only the columns actually released."""
        expired_cols: list[int] = []
        while self.expiry and self.expiry[0][0] <= row_idx:
            end_row, col = heapq.heappop(self.expiry)
            span = self.spans.get(col)
            if span is None or span.reach_idx + 1 != end_row:
                continue
            del self.spans[col]
            remaining = self.reach_counts[span.reach_idx] - 1
            if remaining:
                self.reach_counts[span.reach_idx] = remaining
            else:
                del self.reach_counts[span.reach_idx]
            expired_cols.append(col)
            if span.text:
                del self.text_spans[col]
                self.text_len -= len(span.text)
                self.text_count -= 1
                self.text_version += 1
                run = self.text_run_index.covering_or_next(span.col)
                assert run is not None
                assert run[0] <= span.col
                self._remove_text_run(run[0])
                if run[0] < span.col:
                    self._add_text_run(run[0], span.col)
                span_end = span.col + span.colspan
                if span_end < run[1]:
                    self._add_text_run(span_end, run[1])
            start = span.col
            end: int | None = span.col + span.colspan
            left = self.gaps_by_end.get(start)
            if left is not None:
                self._remove_gap(left)
                start = left
            if end in self.gaps:
                right_end = self.gaps[end]
                self._remove_gap(end)
                end = right_end
            self._add_gap(start, end)
        return expired_cols

    def place(self, cells: Sequence[HtmlCell]) -> list[tuple[int, int, HtmlCell]]:
        """Place own cells in source order, visiting only gaps passed by those cells.

        The third tuple item retains the source cell; the second is the gap's initial start,
        used when opening several spans in that same gap after the row is accepted.
        """
        placed: list[tuple[int, int, HtmlCell]] = []
        cursor = 0
        for cell in cells:
            start = self.gap_index.first_fit(cursor, cell.colspan)
            assert start is not None  # -- the final gap is unbounded --
            col = max(cursor, start)
            placed.append((col, start, cell))
            cursor = col + cell.colspan
        return placed

    def add(self, spans: Sequence[tuple[_OpenSpan, int]]) -> None:
        """Commit new source spans once, splitting only the gaps they occupy."""
        right_of_initial_gap: dict[int, int] = {}
        for span, initial_gap in spans:
            gap_start = right_of_initial_gap.get(initial_gap, initial_gap)
            if gap_start not in self.gaps:
                # -- Conflicting source colspans can consume this gap before a later cell
                # -- opens its rowspan. Its original HTML was already emitted; omit only
                # -- the impossible continuation geometry. --
                continue
            gap_end = self.gaps[gap_start]
            span_end = span.col + span.colspan
            if span.col < gap_start or (gap_end is not None and span_end > gap_end):
                # -- OCR/VLM HTML can overlap a live span. Never corrupt the sparse index
                # -- trying to retain an interval that is not wholly free. --
                continue
            self._remove_gap(gap_start)
            if gap_start < span.col:
                self._add_gap(gap_start, span.col)
            if gap_end is None or span_end < gap_end:
                self._add_gap(span_end, gap_end)
            right_of_initial_gap[initial_gap] = span_end
            self.spans[span.col] = span
            self.reach_counts[span.reach_idx] = self.reach_counts.get(span.reach_idx, 0) + 1
            if span.text:
                self.text_spans[span.col] = span
                self.text_len += len(span.text)
                self.text_count += 1
                self.text_version += 1
                start = span.col
                end = span.col + span.colspan
                left = self.text_runs_by_end.get(start)
                if left is not None:
                    self._remove_text_run(left)
                    start = left
                right = self.text_runs.get(end)
                if right is not None:
                    self._remove_text_run(end)
                    end = right
                self._add_text_run(start, end)
            heapq.heappush(self.expiry, (span.reach_idx + 1, span.col))

    def uniform_cover(self) -> tuple[int, int] | None:
        """Return (width, reach) when spans densely cover the left columns."""
        if not self.spans or len(self.reach_counts) != 1:
            return None
        if len(self.gaps) != 1:
            return None
        width = self.gap_index.trailing_gap_start()
        return width, next(iter(self.reach_counts))

    def _add_gap(self, start: int, end: int | None) -> None:
        self.gaps[start] = end
        if end is not None:
            self.gaps_by_end[end] = start
        self.gap_index.insert(start, end)

    def _add_text_run(self, start: int, end: int) -> None:
        self.text_runs[start] = end
        self.text_runs_by_end[end] = start
        self.text_run_index.insert(start, end)

    def _remove_text_run(self, start: int) -> None:
        end = self.text_runs.pop(start)
        del self.text_runs_by_end[end]
        self.text_run_index.delete(start)

    def _remove_gap(self, start: int) -> None:
        end = self.gaps.pop(start)
        if end is not None:
            del self.gaps_by_end[end]
        self.gap_index.delete(start)


class _FragmentCell:
    """A fragment cell whose blank rowspan is finalized when its interval closes."""

    __slots__ = ("col", "width", "start_row", "html")

    def __init__(self, col: int, width: int, start_row: int, html: str) -> None:
        self.col = col
        self.width = width
        self.start_row = start_row
        self.html = html


class _HtmlTableSplitter:
    """Produces (text, html) pairs for a `<table>` HtmlElement.

    Each chunk contains a whole number of rows whenever possible. An oversized row is split on an
    even cell boundary and a single cell that is by itself too big to fit in the chunking window
    is divided by text-splitting.

    The returned `html` value is always a parseable HTML `<table>` subtree.
    """

    def __init__(self, table_element: HtmlTable, opts: ChunkingOptions, header_row_count: int = 0):
        self._table_element = table_element
        self._opts = opts
        self._header_row_count = max(0, header_row_count)

    @classmethod
    def iter_subtables(
        cls, table_element: HtmlTable, opts: ChunkingOptions, header_row_count: int = 0
    ) -> Iterator[TextAndHtml]:
        """Generate (text, html) pair for each split of this table pre-chunk.

        Each split is on an even row boundary whenever possible, falling back to even cell and even
        word boundaries when a row or cell is by itself oversized, respectively.
        """
        return cls(table_element, opts, header_row_count=header_row_count)._iter_subtables()

    def _iter_subtables(self) -> Iterator[TextAndHtml]:
        """Generate (text, html) pairs containing as many whole rows as will fit in window.

        Rows joined by an active `rowspan` are kept together as one atomic group, since splitting
        them would leave a `rowspan` overclaiming rows and misplace every following row's columns.
        Falls back to splitting into whole cells when a single row (or rowspan-bound group) is by
        itself too big to fit in the chunking window.
        """
        is_first_chunk = True
        accum = _RowAccumulator(maxlen=self._maxlen(is_first_chunk), measure=self._opts.measure)
        # -- index of the first row of `group` and of the first row accumulated in `accum` --
        row_idx = accum_row_idx = 0

        def iter_nonblank_chunks(
            pairs: Iterable[TextAndHtml], first_row_idx: int
        ) -> Iterator[TextAndHtml]:
            """Generate chunk for each `pairs` item that has text, skipping blank fragments.

            A run of empty cells flushed ahead of an oversized cell, or trailing empty rows, has
            no text to chunk and would otherwise become an empty `TableChunk`. Skipped leading
            fragments can hold header rows though, like an image-only header, so the first chunk
            kept gets back the header rows ahead of `first_row_idx`, the first row `pairs` covers.
            """
            nonlocal is_first_chunk
            for text, html in pairs:
                if not text.strip():
                    continue
                if is_first_chunk and (skipped := min(first_row_idx, len(self._header_rows))):
                    html = self._prepend_header_rows_html(
                        html, self._original_header_rows_html(skipped)
                    )
                yield self._prepend_repeated_headers(text, html, is_first_chunk)
                is_first_chunk = False

        for group, group_bounds, group_is_clipped in self._iter_rowspan_bound_row_groups():
            # -- flush before crossing a row-group boundary only if a clipped span is already
            # -- accumulated (see `crosses_a_row_group_unsafely_if_extended`); `group_bounds`
            # -- below is what actually guarantees an emitted rowspan can never overreach --
            if (
                accum.last_row_group_key is not None
                and group[0].row_group_key is not accum.last_row_group_key
                and accum.crosses_a_row_group_unsafely_if_extended
            ):
                yield from iter_nonblank_chunks(accum.flush(), accum_row_idx)
                accum = _RowAccumulator(
                    maxlen=self._maxlen(is_first_chunk), measure=self._opts.measure
                )
                accum_row_idx = row_idx
            if not accum.will_fit(group):
                yield from iter_nonblank_chunks(accum.flush(), accum_row_idx)
                accum = _RowAccumulator(
                    maxlen=self._maxlen(is_first_chunk), measure=self._opts.measure
                )
                accum_row_idx = row_idx
            if accum.will_fit(group):
                accum.add_rows(group, group_bounds, is_clipped=group_is_clipped)
            elif len(group) == 1:  # -- a single row is bigger than the chunking window --
                # -- bound the span even though this row is emitted alone: a caller reassembling
                # -- chunks later (`reconstruct_table_from_chunks()`) would otherwise see it reach
                # -- into whatever rows follow in the reassembled table --
                bounded_row = group[0].row_clipped_to_rows(group_bounds[0])
                yield from iter_nonblank_chunks(
                    self._iter_row_splits(
                        # -- this generator can yield multiple fragments; size every fragment for
                        # -- the continuation case because all but its first yield carry headers --
                        bounded_row,
                        maxlen=self._maxlen(False),
                    ),
                    row_idx,
                )
                accum = _RowAccumulator(
                    maxlen=self._maxlen(is_first_chunk), measure=self._opts.measure
                )
                accum_row_idx = row_idx + 1
            else:
                # -- A rowspan-bound group doesn't fit even in an empty chunking window; split it
                # -- like an ordinary oversized row, re-materializing any covered column a
                # -- fragment boundary separates from the row whose rowspan declares it.
                for text, html, first_row_offset in self._iter_oversized_group_splits(
                    # -- this generator can yield multiple fragments; size every fragment for
                    # -- the continuation case because all but its first yield carry headers --
                    group,
                    maxlen=self._maxlen(False),
                ):
                    yield from iter_nonblank_chunks(((text, html),), row_idx + first_row_offset)
                accum = _RowAccumulator(
                    maxlen=self._maxlen(is_first_chunk), measure=self._opts.measure
                )
                accum_row_idx = row_idx + len(group)
            row_idx += len(group)

        yield from iter_nonblank_chunks(accum.flush(), accum_row_idx)

    def _iter_rowspan_bound_row_groups(
        self,
    ) -> Iterator[tuple[tuple[HtmlRow, ...], tuple[int, ...], bool]]:
        """Group consecutive rows that a `rowspan` binds together.

        A row whose cell declares `rowspan=N` binds the next `N-1` rows to it, since splitting
        them across chunks would misplace their cells or overclaim the span's row count. A
        positive `rowspan` is bound by its true reach, clamped only to the table's last row --
        HTML allows a span to cross a `<thead>`/`<tbody>`/`<tfoot>` boundary, with the
        continuation rows in the next row-group omitting the covered column. `rowspan="0"` (HTML's
        "span every remaining row") has no literal count to reach with, so it clips to its own
        row-group's last row instead (see `_group_last_idx`). A group's far edge is the max reach
        of every span opened within it (standard overlapping-interval merge); a clipped span is
        always yielded rather than dropped.

        Yields, per group: the rows, a same-length tuple of per-row safe rowspan bounds (consumed
        by `HtmlRow.html_clipped_to_rows()` so an emitted rowspan can never claim a row that isn't
        actually present in its chunk), and a bool for whether the group's far edge was clipped
        (used by `_RowAccumulator.crosses_a_row_group_unsafely_if_extended` to avoid packing a
        clipped group together with a different row-group's rows).
        """
        rows = list(self._table_element.iter_rows())
        n = len(rows)
        group_last_idx = self._group_last_idx(rows)
        reach = [0] * n
        clipped = [False] * n
        for idx, row in enumerate(rows):
            if row.max_rowspan is None:
                reach[idx] = group_last_idx[idx]
                clipped[idx] = True
            else:
                declared_reach = idx + row.max_rowspan - 1
                reach[idx] = min(declared_reach, n - 1)
                clipped[idx] = declared_reach > n - 1

        group_start = 0
        group_end = -1  # -- index of the furthest row any span opened so far reaches --
        for idx in range(n):
            group_end = max(group_end, reach[idx])
            if idx == group_end:
                bound = tuple(group_end - i + 1 for i in range(group_start, idx + 1))
                yield (
                    tuple(rows[group_start : idx + 1]),
                    bound,
                    any(clipped[group_start : idx + 1]),
                )
                group_start = idx + 1

    @staticmethod
    def _group_last_idx(rows: Sequence[HtmlRow]) -> list[int]:
        """For each row-index in `rows`, the index of the last row sharing its row-group.

        Rows are grouped by identity of `HtmlRow.row_group_key`. Used only to bound a
        `rowspan="0"` cell, the one span variety that is scoped to its own row-group rather than
        bound by a literal count.
        """
        n = len(rows)
        last_idx = [0] * n
        i = 0
        while i < n:
            key = rows[i].row_group_key
            j = i
            while j + 1 < n and rows[j + 1].row_group_key is key:
                j += 1
            for k in range(i, j + 1):
                last_idx[k] = j
            i = j + 1
        return last_idx

    def _iter_oversized_group_splits(
        self, group: tuple[HtmlRow, ...], maxlen: int
    ) -> Iterator[tuple[str, str, int]]:
        """Split a rowspan-bound `group` too big to fit even an empty chunking window.

        Generates (text, html, first_row_offset) triples, where `first_row_offset` is the index
        within `group` of the first source row the fragment represents.

        Rows are packed in order like an ordinary sequence, falling back to `_iter_row_splits`
        for a single row still too big alone. A column covered only by an earlier row's
        `rowspan` -- and so absent from a later row's own `<tr>` -- is re-materialized as a fresh
        cell at a fragment boundary, with the copy's `rowspan` limited to the rows in that
        fragment. The covering text repeats when it fits with the row. When it would force a
        cell-level fallback, a blank covering cell keeps the column geometry without re-splitting
        the same long text on every covered row.
        """
        n = len(group)
        group_last_idx = self._group_last_idx(group)
        active = _ActiveSpanLedger()
        oversized_carry_cols: set[int] = set()
        fragment_cells: list[list[str | _FragmentCell]] = []
        fragment_texts: list[list[str]] = []
        fragment_text_count = 0
        fragment_char_len = 0
        fragment_carry_cost = 0
        fragment_blank_per_row = False
        fragment_text_cover_per_row = False
        fragment_blank_runs: dict[int, tuple[int, _FragmentCell]] = {}
        fragment_blank_index = _GapIndex()
        fragment_text_expiry: list[tuple[int, int, int]] = []
        fragment_width = 0
        fragment_first_idx = 0
        carry_measure_version = -1
        carry_measure_value = 0
        carry_probe_budget = 2 * max(maxlen, 256)
        additive_char_measure = (
            not self._opts.use_token_counting
            and getattr(self._opts.measure, "__func__", None) is ChunkingOptions.measure
        )

        def commit_spans(new_spans: list[tuple[_OpenSpan, int]]) -> None:
            nonlocal fragment_carry_cost
            active.add(new_spans)
            for span, _gap in new_spans:
                if (
                    active.spans.get(span.col) is span
                    and span.text
                    and (len(span.text) if additive_char_measure else self._opts.measure(span.text))
                    > maxlen
                ):
                    oversized_carry_cols.add(span.col)
            # Own rowspans in this fragment stay in future whole-candidate probes.
            # Charge only accepted text spans; active spans may be blanked on fallback.
            if fragment_cells and not additive_char_measure:
                fragment_carry_cost += sum(
                    len(span.text) + 1
                    for span, _gap in new_spans
                    if span.text and active.spans.get(span.col) is span
                )

        def append_row(cells: Sequence[str | _FragmentCell], texts: list[str]) -> None:
            nonlocal fragment_text_count, fragment_char_len
            fragment_cells.append(list(cells))
            fragment_texts.append(texts)
            if texts:
                fragment_char_len += sum(map(len, texts)) + len(texts) - 1
                if fragment_text_count:
                    fragment_char_len += 1
                fragment_text_count += len(texts)

        def open_fragment_blank(start: int, end: int, row_cells: list[_FragmentCell]) -> None:
            if start >= end:
                return
            cell = _FragmentCell(
                start, end - start, len(fragment_cells), _format_td("", end - start)
            )
            fragment_blank_runs[start] = end, cell
            fragment_blank_index.insert(start, end)
            row_cells.append(cell)

        def close_fragment_blank(
            start: int, row_cells: list[_FragmentCell] | None = None
        ) -> tuple[int, _FragmentCell]:
            end, cell = fragment_blank_runs.pop(start)
            fragment_blank_index.delete(start)
            if cell.start_row == len(fragment_cells):
                assert row_cells is not None
                cell.html = ""
            else:
                cell.html = _format_td("", cell.width, len(fragment_cells) - cell.start_row)
            return end, cell

        def cut_fragment_blanks(start: int, end: int, row_cells: list[_FragmentCell]) -> None:
            cursor = start
            while (run := fragment_blank_index.covering_or_next(cursor)) is not None:
                run_start, run_end = run
                if run_start >= end:
                    break
                close_fragment_blank(run_start, row_cells)
                if run_start < start:
                    open_fragment_blank(run_start, start, row_cells)
                if end < run_end:
                    open_fragment_blank(end, run_end, row_cells)
                cursor = run_end

        def start_fragment_text_cover(cells: list[str]) -> None:
            """Index initial blank intervals and label expiry without later row scans."""
            nonlocal fragment_width
            row = HtmlRow(_HtmlTableSplitter._parse_row_fragment(f"<tr>{''.join(cells)}</tr>"))
            col = 0
            for offset, cell in enumerate(row.iter_cells()):
                end = col + cell.colspan
                if cell.text:
                    heapq.heappush(
                        fragment_text_expiry,
                        (len(fragment_cells) - 1 + (cell.rowspan or 1), col, end),
                    )
                else:
                    output = _FragmentCell(
                        col, cell.colspan, len(fragment_cells) - 1, cells[offset]
                    )
                    fragment_cells[-1][offset] = output
                    fragment_blank_runs[col] = end, output
                    fragment_blank_index.insert(col, end)
                col = end
            fragment_width = col

        def append_fragment_text_cover_row(
            placed: Sequence[tuple[int, int, HtmlCell]], idx: int, texts: list[str]
        ) -> None:
            """Process only labels that expire and own cells that open on this row."""
            nonlocal fragment_width
            row_cells: list[_FragmentCell] = []
            while fragment_text_expiry and fragment_text_expiry[0][0] <= len(fragment_cells):
                _expiry, start, end = heapq.heappop(fragment_text_expiry)
                open_fragment_blank(start, end, row_cells)
            own_end = max((col + cell.colspan for col, _gap, cell in placed), default=0)
            width = max(fragment_width, active.gap_index.trailing_gap_start(), own_end)
            if fragment_width < width:
                open_fragment_blank(fragment_width, width, row_cells)
                fragment_width = width
            for col, _gap, cell in placed:
                if not cell.text:
                    continue
                end = col + cell.colspan
                cut_fragment_blanks(col, end, row_cells)
                row_cells.append(
                    _FragmentCell(col, cell.colspan, len(fragment_cells), own_cell_html(cell, idx))
                )
                reach = (
                    group_last_idx[idx]
                    if cell.rowspan is None
                    else min(idx + cell.rowspan - 1, n - 1)
                )
                heapq.heappush(
                    fragment_text_expiry, (len(fragment_cells) + reach - idx + 1, col, end)
                )
            row_cells.sort(key=lambda cell: cell.col)
            append_row(row_cells, texts)

        def own_cell_html(cell: HtmlCell, idx: int) -> str:
            """Resolve a zero rowspan against its source section, before fragment clipping."""
            if cell.rowspan is not None:
                return cell.html
            section_remaining = group_last_idx[idx] - idx + 1
            if not cell.text:
                return _format_td("", cell.colspan, section_remaining)
            td = copy.deepcopy(cell._td)
            if section_remaining <= 1:
                td.attrib.pop("rowspan", None)
            else:
                td.attrib["rowspan"] = str(section_remaining)
            return tostring(td, encoding=str)

        def carried_text_measure() -> int:
            """Cache the configured measure of live labels between ledger changes."""
            nonlocal carry_measure_version, carry_measure_value
            if additive_char_measure:
                return active.text_len + max(0, active.text_count - 1)
            if carry_measure_version != active.text_version:
                joined = " ".join(
                    span.text for span in sorted(active.text_spans.values(), key=lambda s: s.col)
                )
                carry_measure_value = self._opts.measure(joined)
                carry_measure_version = active.text_version
            return carry_measure_value

        def materialize(
            placed: Sequence[tuple[int, int, HtmlCell]], idx: int, carry_text: bool = True
        ) -> tuple[list[str], list[str]]:
            """Merge incoming spans with own cells only at a real fragment boundary."""
            incoming = sorted(active.spans.values(), key=lambda span: span.col)
            cells: list[str] = []
            texts: list[str] = []
            col = 0
            own_idx = span_idx = 0
            while own_idx < len(placed) or span_idx < len(incoming):
                own_col = placed[own_idx][0] if own_idx < len(placed) else None
                span_col = incoming[span_idx].col if span_idx < len(incoming) else None
                if span_col is not None and (own_col is None or span_col < own_col):
                    span = incoming[span_idx]
                    span_idx += 1
                    if col < span.col:
                        cells.append(_format_td("", span.col - col))
                    cells.append(
                        _format_td(
                            span.text if carry_text else "", span.colspan, span.reach_idx - idx + 1
                        )
                    )
                    if carry_text and span.text:
                        texts.append(span.text)
                    col = span.col + span.colspan
                else:
                    assert own_col is not None
                    cell = placed[own_idx][2]
                    own_idx += 1
                    if col < own_col:
                        cells.append(_format_td("", own_col - col))
                    cells.append(own_cell_html(cell, idx))
                    if cell.text:
                        texts.append(cell.text)
                    col = own_col + cell.colspan
            return cells, texts

        def materialize_blank_compact(
            placed: Sequence[tuple[int, int, HtmlCell]], idx: int
        ) -> list[str]:
            """Represent covered columns as blank runs without visiting retained spans."""
            cells: list[str] = []
            col = 0
            for own_col, _gap, cell in placed:
                if col < own_col:
                    cells.append(_format_td("", own_col - col))
                cells.append(own_cell_html(cell, idx))
                col = own_col + cell.colspan
            trailing_col = active.gap_index.trailing_gap_start()
            if col < trailing_col:
                cells.append(_format_td("", trailing_col - col))
            return cells

        def materialize_compact_text_cover(
            placed: Sequence[tuple[int, int, HtmlCell]], idx: int, emit_text: bool
        ) -> tuple[list[str], list[str]]:
            """Represent blank geometry as runs while retaining live text spans.

            Text spans are emitted only at a fragment boundary. On later rows their
            already emitted rowspans occupy those columns, so omit them entirely.
            """
            cells: list[str] = []
            texts: list[str] = []
            if not emit_text:
                col = own_idx = 0
                trailing_col = active.gap_index.trailing_gap_start()
                while own_idx < len(placed) or col < trailing_col:
                    own_col = placed[own_idx][0] if own_idx < len(placed) else None
                    run = active.text_run_index.covering_or_next(col)
                    if run is not None and run[0] < (
                        own_col if own_col is not None else trailing_col
                    ):
                        if col < run[0]:
                            cells.append(_format_td("", run[0] - col))
                        col = run[1]
                    elif own_col is not None:
                        cell = placed[own_idx][2]
                        own_idx += 1
                        if col < own_col:
                            cells.append(_format_td("", own_col - col))
                        cells.append(
                            _format_td("", cell.colspan)
                            if not cell.text
                            else own_cell_html(cell, idx)
                        )
                        if cell.text:
                            texts.append(cell.text)
                        col = own_col + cell.colspan
                    else:
                        cells.append(_format_td("", trailing_col - col))
                        break
                return cells, texts

            incoming = sorted(active.text_spans.values(), key=lambda span: span.col)
            col = own_idx = span_idx = 0
            while own_idx < len(placed) or span_idx < len(incoming):
                own_col = placed[own_idx][0] if own_idx < len(placed) else None
                span_col = incoming[span_idx].col if span_idx < len(incoming) else None
                if span_col is not None and (own_col is None or span_col < own_col):
                    span = incoming[span_idx]
                    span_idx += 1
                    if col < span.col:
                        cells.append(_format_td("", span.col - col))
                    if emit_text:
                        cells.append(_format_td(span.text, span.colspan, span.reach_idx - idx + 1))
                        texts.append(span.text)
                    col = span.col + span.colspan
                else:
                    assert own_col is not None
                    cell = placed[own_idx][2]
                    own_idx += 1
                    if col < own_col:
                        cells.append(_format_td("", own_col - col))
                    cells.append(
                        _format_td("", cell.colspan) if not cell.text else own_cell_html(cell, idx)
                    )
                    if cell.text:
                        texts.append(cell.text)
                    col = own_col + cell.colspan
            trailing_col = active.gap_index.trailing_gap_start()
            if col < trailing_col:
                cells.append(_format_td("", trailing_col - col))
            return cells, texts

        def materialize_uniform_cover(
            placed: Sequence[tuple[int, int, HtmlCell]], idx: int, width: int, reach: int
        ) -> tuple[list[str], list[str]]:
            """Emit text cells and blank runs for a dense single-expiry cover."""
            cells: list[str] = []
            texts: list[str] = []
            col = 0
            remaining_rows = reach - idx + 1
            for span in sorted(active.text_spans.values(), key=lambda span: span.col):
                if col < span.col:
                    cells.append(_format_td("", span.col - col, remaining_rows))
                cells.append(_format_td(span.text, span.colspan, remaining_rows))
                texts.append(span.text)
                col = span.col + span.colspan
            if col < width:
                cells.append(_format_td("", width - col, remaining_rows))
            col = width
            for own_col, _gap, cell in placed:
                if col < own_col:
                    cells.append(_format_td("", own_col - col))
                cells.append(own_cell_html(cell, idx))
                if cell.text:
                    texts.append(cell.text)
                col = own_col + cell.colspan
            return cells, texts

        def fits(texts: Sequence[str]) -> bool:
            nonlocal carry_probe_budget
            if not texts:
                return True
            if additive_char_measure:
                extra = sum(map(len, texts)) + len(texts) - 1
                return fragment_char_len + extra + bool(fragment_text_count) <= maxlen
            if fragment_carry_cost:
                if fragment_carry_cost > carry_probe_budget:
                    return False
                carry_probe_budget -= fragment_carry_cost
            joined = " ".join(t for row_texts in fragment_texts for t in row_texts)
            candidate = f"{joined} {' '.join(texts)}" if joined else " ".join(texts)
            return self._opts.measure(candidate) <= maxlen

        def flush_fragment() -> Iterator[tuple[str, str, int]]:
            nonlocal fragment_cells, fragment_texts, fragment_text_count, fragment_char_len
            nonlocal fragment_blank_per_row
            nonlocal fragment_text_cover_per_row
            nonlocal fragment_blank_runs, fragment_blank_index, fragment_text_expiry, fragment_width
            nonlocal fragment_carry_cost
            if not fragment_cells:
                return
            for start in list(fragment_blank_runs):
                close_fragment_blank(start)
            m = len(fragment_cells)
            trs: list[str] = []
            for k, cells in enumerate(fragment_cells):
                bound = m - k
                html_cells = "".join(cell if isinstance(cell, str) else cell.html for cell in cells)
                tr = _HtmlTableSplitter._parse_row_fragment(f"<tr>{html_cells}</tr>")
                row = HtmlRow(tr)
                trs.append(
                    row.html_clipped_to_rows(bound)
                    if row.max_rowspan is None or row.max_rowspan > bound
                    else row.html
                )
            text = " ".join(t for row_texts in fragment_texts for t in row_texts)
            html = f"<table>{''.join(trs)}</table>"
            fragment_cells, fragment_texts = [], []
            fragment_text_count = fragment_char_len = 0
            fragment_carry_cost = 0
            fragment_blank_per_row = False
            fragment_text_cover_per_row = False
            fragment_blank_runs = {}
            fragment_blank_index = _GapIndex()
            fragment_text_expiry = []
            fragment_width = 0
            yield text, html, fragment_first_idx

        for idx, row in enumerate(group):
            for expired_col in active.expire(idx):
                oversized_carry_cols.discard(expired_col)
            placed = active.place(list(row.iter_cells()))
            cells = [own_cell_html(cell, idx) for _col, _gap, cell in placed]
            texts = [cell.text for _col, _gap, cell in placed if cell.text]
            if idx:
                carry_probe_budget = min(
                    2 * max(maxlen, 256),
                    carry_probe_budget + sum(map(len, texts)) + len(placed),
                )
            new_spans: list[tuple[_OpenSpan, int]] = []
            for col, gap, cell in placed:
                reach = (
                    group_last_idx[idx]
                    if cell.rowspan is None
                    else min(idx + cell.rowspan - 1, n - 1)
                )
                if reach > idx:
                    new_spans.append((_OpenSpan(col, cell.colspan, cell.text, reach), gap))
            if fragment_cells and fits(texts):
                if fragment_text_cover_per_row:
                    append_fragment_text_cover_row(placed, idx, texts)
                else:
                    packed_cells = (
                        materialize_blank_compact(placed, idx) if fragment_blank_per_row else cells
                    )
                    append_row(packed_cells, texts)
                commit_spans(new_spans)
                if fragment_blank_per_row and not fragment_text_cover_per_row and new_spans:
                    yield from flush_fragment()
                continue

            yield from flush_fragment()
            # -- every path below starts a new fragment with this row --
            fragment_first_idx = idx

            own_measure = self._opts.measure(" ".join(texts))
            own_fits = own_measure <= maxlen
            # -- For ordinary character measurement, decide whether carried text fits
            # -- before escaping and formatting potentially huge retained cells. --
            carry_fits = (
                False
                if oversized_carry_cols or not own_fits
                else (
                    active.text_len
                    + sum(map(len, texts))
                    + max(0, active.text_count + len(texts) - 1)
                    <= maxlen
                    if additive_char_measure
                    else None
                )
            )
            strategic_blank_carry = False
            if carry_fits is not False and active.text_count:
                # -- Bound optional repeated context by its serialized size per row.
                # -- In token mode use the label count as a lower bound on token cost:
                # -- rejected carry must not sort and remeasure the entire live set. --
                own_step = (
                    sum(map(len, texts)) + len(texts)
                    if additive_char_measure
                    else max(1, own_measure)
                )
                carry_lower_bound = (
                    active.text_len + active.text_count - 1
                    if additive_char_measure
                    else active.text_count
                )
                optimistic_rows = max(1, (maxlen - carry_lower_bound) // max(1, own_step))
                repeat_cost = carry_lower_bound if additive_char_measure else active.text_len
                allowed_cost = 16 if additive_char_measure else 4
                if (
                    repeat_cost > allowed_cost * optimistic_rows
                    and (
                        active.text_count >= 16
                        or repeat_cost >= 256
                        or 4 * carry_lower_bound >= 3 * maxlen
                    )
                ) or (not additive_char_measure and active.text_len >= max(256, maxlen // 2)):
                    carry_fits = False
                    strategic_blank_carry = True
                if not strategic_blank_carry:
                    probe_cost = active.text_len + active.text_count
                    if probe_cost > carry_probe_budget:
                        carry_fits = False
                        strategic_blank_carry = True
                    else:
                        carry_probe_budget -= probe_cost
            if carry_fits is False:
                mat_cells: list[str] = []
                mat_texts: list[str] = []
            else:
                uniform_cover = active.uniform_cover()
                if uniform_cover is not None:
                    width, reach = uniform_cover
                    mat_cells, mat_texts = materialize_uniform_cover(placed, idx, width, reach)
                    carry_fits = self._opts.measure(" ".join(mat_texts)) <= maxlen
                elif active.spans:
                    # -- Mixed expiries or gaps need a per-row blank scaffold. Retained
                    # -- text spans remain as bounded rowspans across packed rows. --
                    mat_cells, mat_texts = materialize_compact_text_cover(
                        placed, idx, bool(active.text_count)
                    )
                    carry_fits = self._opts.measure(" ".join(mat_texts)) <= maxlen
                    fragment_blank_per_row = True
                    fragment_text_cover_per_row = bool(active.text_count)
                else:
                    mat_cells, mat_texts = materialize(placed, idx)
                    carry_fits = self._opts.measure(" ".join(mat_texts)) <= maxlen
            if carry_fits:
                append_row(mat_cells, mat_texts)
                # This fragment copied active cover text. Later candidate probes
                # remeasure it even after the source span expires.
                fragment_carry_cost = active.text_len + active.text_count
                if fragment_text_cover_per_row:
                    start_fragment_text_cover(mat_cells)
            else:
                # -- even this single row, with its covered columns materialized, is too big to
                # -- fit alone. Keep incoming spans as blank geometry in its cell-level
                # -- fragments: their text was emitted earlier and repeating a long covering
                # -- cell on every source row would multiply both output size and work. --
                if own_fits:
                    # -- Blank every active cover in this row; later packed rows will
                    # -- receive their own compact blank columns. --
                    fallback_cells = materialize_blank_compact(placed, idx)
                    append_row(fallback_cells, texts)
                    fragment_blank_per_row = True
                    fragment_text_cover_per_row = strategic_blank_carry
                    if strategic_blank_carry:
                        start_fragment_text_cover(fallback_cells)
                    # -- If the carry text could fit with a later, smaller row, let that row
                    # -- start a fresh fragment and recover its covering context. A carry too
                    # -- long to fit even alone stays blank while ordinary rows accumulate;
                    # -- otherwise it would be split again on every covered source row. --
                    if (
                        not strategic_blank_carry
                        and not oversized_carry_cols
                        and carried_text_measure() <= maxlen
                    ):
                        yield from flush_fragment()
                else:
                    # -- Cell splits are singleton rows, so compact their blank geometry
                    # -- directly without visiting every retained span. --
                    fallback_cells = materialize_blank_compact(placed, idx)
                    tr = _HtmlTableSplitter._parse_row_fragment(
                        f"<tr>{''.join(fallback_cells)}</tr>"
                    )
                    bounded_row = HtmlRow(tr).row_clipped_to_rows(1)
                    # -- One colspan represents a run of plain blank cells, preserving
                    # -- column geometry without hundreds of repeated empty tags. --
                    compact_cells: list[str] = []
                    blank_cols = 0
                    for cell in bounded_row.iter_cells():
                        if cell.html == _format_td("", cell.colspan):
                            blank_cols += cell.colspan
                            continue
                        if blank_cols:
                            compact_cells.append(_format_td("", blank_cols))
                            blank_cols = 0
                        compact_cells.append(cell.html)
                    if blank_cols:
                        compact_cells.append(_format_td("", blank_cols))
                    bounded_row = HtmlRow(
                        _HtmlTableSplitter._parse_row_fragment(f"<tr>{''.join(compact_cells)}</tr>")
                    )
                    empty_markup_len = sum(
                        len(cell.html) for cell in bounded_row.iter_cells() if not cell.text
                    )
                    # -- An infeasible blank scaffold must not force one-character text
                    # -- fragments for the entire oversized cell. --
                    split_maxlen = (
                        maxlen if self._opts.use_token_counting else maxlen - empty_markup_len
                    )
                    min_text_fragment_len = max(
                        len(f"<table><tr>{_format_td('x', cell.colspan)}</tr></table>")
                        for _col, _gap, cell in placed
                        if cell.text
                    )
                    useful_text_budget = max(1, (maxlen - min_text_fragment_len) // 2)
                    if split_maxlen < min_text_fragment_len + useful_text_budget:
                        # -- The blank scaffold leaves less than half the normal text
                        # -- capacity. Keep the ordinary budget rather than imposing
                        # -- this tiny allowance on every subsequent fragment. --
                        split_maxlen = maxlen
                    pending_empty_cells = ""
                    pending_output: TextAndHtml | None = None
                    for text, html in self._iter_row_splits(bounded_row, maxlen=split_maxlen):
                        if not text:
                            # -- The cell accumulator can flush a blank carry by itself
                            # -- before splitting an oversized own cell. Keep its geometry
                            # -- with the next text-bearing fragment, not as an empty chunk.
                            pending_empty_cells += html[len("<table><tr>") : -len("</tr></table>")]
                            continue
                        if pending_output is not None:
                            yield *pending_output, idx
                        if pending_empty_cells:
                            html = html.replace(
                                "<table><tr>", f"<table><tr>{pending_empty_cells}", 1
                            )
                            pending_empty_cells = ""
                        pending_output = text, html
                    if pending_output is not None:
                        text, html = pending_output
                        if pending_empty_cells:
                            html = html.replace(
                                "</tr></table>", f"{pending_empty_cells}</tr></table>", 1
                            )
                        yield text, html, idx
            commit_spans(new_spans)
            if fragment_blank_per_row and not fragment_text_cover_per_row and new_spans:
                yield from flush_fragment()

        yield from flush_fragment()

    def _iter_row_splits(self, row: HtmlRow, maxlen: int) -> Iterator[TextAndHtml]:
        """Split oversized row into (text, html) pairs containing as many cells as will fit."""
        accum = _CellAccumulator(maxlen=maxlen, measure=self._opts.measure)

        for cell in row.iter_cells():
            # -- if cell won't fit, flush and check again --
            if not accum.will_fit(cell):
                yield from accum.flush()
            # -- if cell fits, add it to accumulator --
            if accum.will_fit(cell):
                accum.add_cell(cell)
            else:  # -- otherwise, single cell is bigger than chunking window --
                yield from self._iter_cell_splits(cell, maxlen=maxlen)

        yield from accum.flush()

    def _iter_cell_splits(self, cell: HtmlCell, maxlen: int) -> Iterator[TextAndHtml]:
        """Split a single oversized cell into sub-sub-sub-table HTML fragments."""
        if self._opts.use_token_counting:
            # -- In token mode, keep token limit but account for HTML overhead in char terms --
            # -- The HTML tags themselves are usually ~10-15 tokens, so we reduce by a small amount
            opts = ChunkingOptions(
                max_tokens=max(1, maxlen - 10),
                tokenizer=self._opts._kwargs.get("tokenizer"),
            )
            split = _TextSplitter(opts)

            remainder = cell.text
            while remainder:
                prior_remainder = remainder
                text, remainder = split(remainder)
                if not text or len(remainder) >= len(prior_remainder):
                    # A single code point can exceed a very small token budget. Preserve it
                    # intact and accept the unavoidable overflow so this loop always advances.
                    text, remainder = prior_remainder[:1], prior_remainder[1:].lstrip()
                yield text, f"<table><tr>{_format_td(text, cell.colspan, rowspan=1)}</tr></table>"
            return

        # -- overhead depends on this cell's own colspan, so derive it from an empty wrapper --
        empty_td = _format_td("", cell.colspan, rowspan=1)
        empty_fragment_len = len(f"<table><tr>{empty_td}</tr></table>")
        budget = max(1, maxlen - empty_fragment_len)

        remaining = cell.text
        while True:
            text, html, remaining = self._split_cell_fragment(
                remaining, cell.colspan, maxlen, budget
            )
            yield text, html
            if not remaining:
                return

    @staticmethod
    def _split_cell_fragment(
        text: str, colspan: int, maxlen: int, budget: int
    ) -> tuple[str, str, str]:
        """Split `text` at a word boundary and format it as a `<td>` fragment, guaranteeing
        `len(html) <= maxlen`.

        `budget` is only an upper bound on the raw-text length handed to the word-boundary
        splitter -- escaping (`&`, `<`, `>`) can expand a raw character into several, so the
        actual formatted length isn't known until after splitting. Binary-searches `budget` for
        the largest word-boundary split whose formatted fragment still fits (valid because a
        larger budget only ever grows the selected raw text, and escaping never shrinks it, so
        formatted length is non-decreasing in `budget`). Falls back to a raw, non-word-boundary
        truncation if even a single raw character can't fit (e.g. a lone `&` whose escaped form
        alone is longer than the room left). Returns `(split_text, html, remainder)`.
        """
        lo, hi, best = 1, budget, None
        while lo <= hi:
            mid = (lo + hi) // 2
            split = _TextSplitter(ChunkingOptions(max_characters=mid))
            split_text, remainder = split(text)
            html = f"<table><tr>{_format_td(split_text, colspan, rowspan=1)}</tr></table>"
            if len(html) <= maxlen:
                best = (split_text, html, remainder)
                lo = mid + 1
            else:
                hi = mid - 1

        return (
            best
            if best is not None
            else _HtmlTableSplitter._truncate_cell_fragment(text, colspan, maxlen)
        )

    @staticmethod
    def _truncate_cell_fragment(text: str, colspan: int, maxlen: int) -> tuple[str, str, str]:
        """Binary-search the longest raw-text prefix of `text` whose escaped, formatted `<td>`
        fragment fits within `maxlen`, ignoring word boundaries.

        `html.escape()` never shrinks a character, so formatted length is non-decreasing in
        prefix length, making the search valid. A one-character prefix is used even if it still
        overflows (a fixed `colspan` attribute makes the wrapper itself too large for `maxlen`)
        so the caller always makes forward progress on `text`.
        """
        lo, hi, best = 0, len(text), 0
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = f"<table><tr>{_format_td(text[:mid], colspan, rowspan=1)}</tr></table>"
            if len(candidate) <= maxlen:
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        best = max(best, 1) if text else 0

        split_text = text[:best]
        html = f"<table><tr>{_format_td(split_text, colspan, rowspan=1)}</tr></table>"
        return split_text, html, text[best:]

    @cached_property
    def _header_text(self) -> str:
        """Concatenated text for leading header rows identified by caller."""
        return " ".join(text for row in self._header_rows for text in row.iter_cell_texts())

    @cached_property
    def _header_rows(self) -> tuple[HtmlRow, ...]:
        """Leading rows that should be repeated on continuation chunks, if any."""
        if self._header_row_count <= 0:
            return ()

        rows: list[HtmlRow] = []
        for idx, row in enumerate(self._table_element.iter_rows()):
            if idx >= self._header_row_count:
                break
            rows.append(row)
        return tuple(rows)

    @cached_property
    def _header_rows_html(self) -> str:
        """HTML for repeated header rows, preserving header semantics."""
        if not self._header_rows:
            return ""

        n = len(self._header_rows)
        rows_html = "".join(
            self._as_header_row_html(row, max_rowspan=n - i)
            for i, row in enumerate(self._header_rows)
        )
        return f"<thead>{rows_html}</thead>"

    @cached_property
    def carried_over_header_row_count(self) -> int:
        """Header-row count prepended to each continuation chunk, or 0 when disabled."""
        return len(self._header_rows) if self._should_repeat_headers else 0

    @cached_property
    def _should_repeat_headers(self) -> bool:
        """True when header repetition is enabled and not pathologically expensive."""
        if not self._header_rows:
            return False

        # -- guard against pathological headers where one row consumes more than half the window,
        # -- all repeated rows together leave less than a quarter for continuation content, the
        # -- serialized header markup is disproportionate to the window, or the remaining window
        # -- would force an oversized body cell into one-unit fragments.
        return (
            self._max_header_row_len <= (self._opts.hard_max + 1) // 2
            and self._header_text_len <= (3 * self._opts.hard_max) // 4
            and self._opts.measure(self._header_rows_html) <= 4 * self._opts.hard_max
            and not self._would_starve_oversized_body_cell
        )

    @cached_property
    def _would_starve_oversized_body_cell(self) -> bool:
        """True when repetition would leave no usable split budget for an oversized body cell."""
        maxlen = max(1, self._opts.hard_max - self._header_text_len - 1)
        if self._header_text_len > maxlen and any(
            idx < self._header_row_count for idx in self._reduced_budget_header_row_idxs
        ):
            return True

        for idx, row in enumerate(self._table_element.iter_rows()):
            # -- Header rows only need scanning when the real packing decisions can route their
            # -- group into a reduced-budget row/cell split. All body rows are scanned.
            if idx < self._header_row_count and idx not in self._reduced_budget_header_row_idxs:
                continue
            if idx < self._header_row_count:
                row_text_len = self._materialized_row_text_lens[idx]
                if row_text_len <= self._opts.hard_max and row_text_len > maxlen:
                    # -- The oversized-group splitter reserves header room for every fragment.
                    # -- Avoid degrading a size-compliant header row for headers the first
                    # -- fragment would not even carry. --
                    return True
            for cell in row.iter_cells():
                if self._opts.measure(cell.text) <= maxlen:
                    continue
                if self._opts.use_token_counting:
                    if maxlen <= 11:
                        return True
                    split_budget = max(1, maxlen - 10)
                    if any(self._opts.measure(char) > split_budget for char in set(cell.text)):
                        return True
                    continue
                probe = (
                    f"{chr(39)} {chr(39)}" if any(c.isspace() for c in cell.text) else chr(39) * 2
                )
                two_char_fragment_len = len(
                    # -- a quote has the longest `html.escape()` spelling of any character;
                    # -- include a normalized separator when the actual cell has whitespace. --
                    f"<table><tr>{_format_td(probe, cell.colspan, rowspan=1)}</tr></table>"
                )
                if maxlen < two_char_fragment_len:
                    return True
        return False

    @cached_property
    def _materialized_row_text_lens(self) -> tuple[int, ...]:
        """Header-row sizes including text from incoming rowspans materialized at a split."""
        measured: list[int] = []

        for group, _bounds, _is_clipped in self._iter_rowspan_bound_row_groups():
            if len(measured) >= self._header_row_count:
                break
            active: list[tuple[int, str]] = []
            n = len(group)
            row_group_ends = {id(row.row_group_key): idx for idx, row in enumerate(group)}
            for idx, row in enumerate(group):
                if len(measured) >= self._header_row_count:
                    break
                active = [(reach, text) for reach, text in active if reach >= idx]
                texts = [text for _reach, text in active if text]
                texts.extend(row.iter_cell_texts())
                measured.append(self._opts.measure(" ".join(texts)))

                for cell in row.iter_cells():
                    reach = (
                        row_group_ends[id(row.row_group_key)]
                        if cell.rowspan is None
                        else min(idx + cell.rowspan - 1, n - 1)
                    )
                    if reach > idx:
                        active.append((reach, cell.text))

        return tuple(measured)

    @cached_property
    def _reduced_budget_header_row_idxs(self) -> set[int]:
        """Header-row indices that can reach row/cell splitting at the reduced budget."""
        if self._header_row_count <= 0:
            return set()

        at_risk_idxs: set[int] = set()
        start_idx = 0
        is_first_chunk = True
        accum = _RowAccumulator(maxlen=self._opts.hard_max, measure=self._opts.measure)

        for group, bounds, is_clipped in self._iter_rowspan_bound_row_groups():
            if start_idx >= self._header_row_count:
                break

            if (
                accum.last_row_group_key is not None
                and group[0].row_group_key is not accum.last_row_group_key
                and accum.crosses_a_row_group_unsafely_if_extended
            ):
                if any(accum.flush()):
                    is_first_chunk = False
                accum = _RowAccumulator(
                    maxlen=(
                        self._opts.hard_max
                        if is_first_chunk
                        else max(1, self._opts.hard_max - self._header_text_len - 1)
                    ),
                    measure=self._opts.measure,
                )

            if not accum.will_fit(group):
                if any(accum.flush()):
                    is_first_chunk = False
                accum = _RowAccumulator(
                    maxlen=(
                        self._opts.hard_max
                        if is_first_chunk
                        else max(1, self._opts.hard_max - self._header_text_len - 1)
                    ),
                    measure=self._opts.measure,
                )

            if accum.will_fit(group):
                accum.add_rows(group, bounds, is_clipped=is_clipped)
            else:
                stop_idx = min(start_idx + len(group), self._header_row_count)
                at_risk_idxs.update(range(start_idx, stop_idx))
                is_first_chunk = False
                accum = _RowAccumulator(
                    maxlen=max(1, self._opts.hard_max - self._header_text_len - 1),
                    measure=self._opts.measure,
                )

            start_idx += len(group)
        return at_risk_idxs

    @cached_property
    def _max_header_row_len(self) -> int:
        """Largest leading-header row text length."""
        if not self._header_rows:
            return 0
        return max(self._opts.measure(" ".join(row.iter_cell_texts())) for row in self._header_rows)

    @cached_property
    def _header_text_len(self) -> int:
        """Size of repeated header text in chunking units."""
        return self._opts.measure(self._header_text)

    def _maxlen(self, is_first_chunk: bool) -> int:
        """Available size for non-header row content of the next chunk."""
        if is_first_chunk:
            if not self._caption_text:
                return self._opts.hard_max
            # -- the first chunk carries the table caption, plus one separator --
            return self._first_chunk_maxlen_with_caption

        if not self._should_repeat_headers:
            return self._opts.hard_max

        # -- reserve one separator between repeated header text and chunk body text --
        return max(1, self._opts.hard_max - self._header_text_len - 1)

    @cached_property
    def _first_chunk_maxlen_with_caption(self) -> int:
        """Row budget of the first chunk once the caption and its separator are reserved."""
        return self._opts.hard_max - self._opts.measure(self._table_element.caption_text) - 1

    @cached_property
    def _caption_text(self) -> str:
        """Caption text carried by the first chunk, or the empty string when not carried.

        The caption is carried only when it fits beside the first rows: the first chunk must still
        hold the leading rowspan-bound row group as whole rows, plus every header row repeated on
        later chunks, within the hard limit. Otherwise the caption is omitted from every chunk,
        for example when the first row is oversized, the caption itself is long, or the header
        block is a `rowspan="0"` group clipped to its row-group. Carrying it would either exceed
        the hard limit, starve an oversized first row into tiny fragments, or split the header
        block that continuation chunks repeat (which reconstruction relies on).
        """
        caption_text = self._table_element.caption_text
        if not caption_text:
            return ""
        if not self._caption_fits_with_first_rows:
            logger.debug(
                "Omitting the table caption from the chunks of a split table because it does not"
                " fit beside the first rows within the chunk size limit."
            )
            return ""
        return caption_text

    @cached_property
    def _caption_fits_with_first_rows(self) -> bool:
        """True when the caption leaves room for the leading row group and the header block."""
        maxlen = self._first_chunk_maxlen_with_caption
        if maxlen < 1:
            return False

        accum = _RowAccumulator(maxlen=maxlen, measure=self._opts.measure)
        row_count = 0
        for group, group_bounds, group_is_clipped in self._iter_rowspan_bound_row_groups():
            if not accum.will_fit(group) or (
                accum.last_row_group_key is not None
                and group[0].row_group_key is not accum.last_row_group_key
                and accum.crosses_a_row_group_unsafely_if_extended
            ):
                return False
            accum.add_rows(group, group_bounds, is_clipped=group_is_clipped)
            row_count += len(group)
            if row_count >= self.carried_over_header_row_count:
                break
        return True

    def _prepend_caption(self, text: str, html: str) -> TextAndHtml:
        """Prepend the table caption, if carried, to the first chunk."""
        caption_text = self._caption_text
        if not caption_text:
            return text, html

        chunk_text = f"{caption_text} {text}" if text else caption_text
        html_inner = html.removeprefix("<table>")
        return chunk_text, f"<table>{self._table_element.caption_html}{html_inner}"

    def _prepend_repeated_headers(self, text: str, html: str, is_first_chunk: bool) -> TextAndHtml:
        """Prepend the caption to the first chunk and repeated header rows to the others."""
        if is_first_chunk:
            return self._prepend_caption(text, html)
        if not self._should_repeat_headers:
            return text, html

        header_text = self._header_text
        chunk_text = f"{header_text} {text}" if header_text and text else (header_text or text)
        return chunk_text, self._prepend_header_rows_html(html, self._header_rows_html)

    @staticmethod
    def _prepend_header_rows_html(html: str, header_rows_html: str) -> str:
        """Insert `header_rows_html` ahead of the rows in `html`, a `<table>` fragment."""
        html_inner = html.removeprefix("<table>").removesuffix("</table>")
        return f"<table>{header_rows_html}{html_inner}</table>"

    def _original_header_rows_html(self, n: int) -> str:
        """HTML for the first `n` header rows when the first chunk must carry them itself.

        Matches the repeated copies on continuation chunks so reconstruction can pair them up. When
        the header markup is too big to repeat, uses the compact row HTML a chunk's own rows have.
        """
        rows = self._header_rows[:n]
        if not self._should_repeat_headers:
            return "".join(row.html_clipped_to_rows(n - i) for i, row in enumerate(rows))
        rows_html = "".join(
            self._as_header_row_html(row, max_rowspan=n - i) for i, row in enumerate(rows)
        )
        return f"<thead>{rows_html}</thead>"

    @staticmethod
    def _as_header_row_html(row: HtmlRow, max_rowspan: int) -> str:
        """Serialize `row` preserving source HTML while converting direct-child `<td>` to `<th>`.

        Clips any cell's `rowspan` down to `max_rowspan` -- the number of header rows actually
        being prepended -- so a repeated header can never claim rows beyond its own synthetic
        `<thead>` and reach into the continuation chunk's body.
        """
        row_html = row.source_html or row.html
        tr = _HtmlTableSplitter._parse_row_fragment(row_html)
        if tr is None and row.source_html:
            tr = _HtmlTableSplitter._parse_row_fragment(row.html)
        if tr is None:
            return row.html_clipped_to_rows(max_rowspan)

        for cell in tr:
            rowspan = HtmlCell(cell).rowspan
            if rowspan is None or rowspan > max_rowspan:
                if max_rowspan <= 1:
                    cell.attrib.pop("rowspan", None)
                else:
                    cell.attrib["rowspan"] = str(max_rowspan)
            if getattr(cell, "tag", None) == "td":
                cell.tag = "th"

        return tostring(tr, encoding=str)

    @staticmethod
    def _parse_row_fragment(row_html: str):
        """Parse `row_html` and return a `<tr>` element when recoverable."""
        try:
            parsed = fragment_fromstring(row_html)
        except (ParserError, ValueError):
            return None

        if parsed.tag == "tr":
            return parsed

        rows = parsed.xpath(".//tr")
        return rows[0] if rows else None


# -- Scripts written without spaces between words. A word of such a script begins at any -- #
# -- character that is not a combining mark; a spaced script only offers positions after -- #
# -- whitespace. -- #
_UNSPACED_SCRIPT_RUN = regex.compile(
    r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}\p{Tibetan}]+"
)
_COMBINING_MARK = regex.compile(r"\p{M}")


class _TextSplitter:
    """Provides a text-splitting function configured on construction.

    Text is split on the best-available separator, falling-back from the preferred separator
    through a sequence of alternate separators.

    - The separator is removed by splitting so only whitespace strings are suitable separators.
    - A "blank-line" ("\n\n") is unlikely to occur in an element as it would have been used as an
      element boundary during partitioning.

    This is a *callable* object. Constructing it essentially produces a function:

        split = _TextSplitter(opts)
        fragment, remainder = split(s)

    This allows it to be configured with length-options etc. on construction and used throughout a
    chunking operation on a given element-stream.

    When `split_on_sentences` is True, the end of a sentence is preferred over any separator.
    """

    def __init__(self, opts: ChunkingOptions, split_on_sentences: bool = False):
        self._opts = opts
        self._split_on_sentences = split_on_sentences
        self._max_token_chars: int | None = None
        # -- Sentence ends are found once per element text, in blocks, and reused for every chunk
        # -- split from it. `_text` is that text, `_blocks` maps a block index to the sentence ends
        # -- found in it. The string being split is `_text` from `_offset` on, except that its
        # -- first `_unmapped` characters (an overlap tail) are not part of `_text`.
        self._text = ""
        self._blocks: dict[int, list[int]] = {}
        self._offset = 0
        self._unmapped = 0
        self._last_remainder: str | None = None
        # -- length of the part of the last remainder that is an unchanged suffix of the string it
        # -- was split from; everything before it is an overlap tail and separator --
        self._kept_len = 0

    def __call__(
        self,
        s: str,
        prefix_len: int = 0,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
    ) -> tuple[str, str]:
        """Return pair of strings split from `s` on the best match of configured patterns.

        See `._split()`. When splitting on sentences, this also tracks where `s` lies in the text it
        was split from, so sentence ends found for one chunk are reused for the next.
        """
        if not self._split_on_sentences:
            return self._split(s, prefix_len, on_prefix_dropped=on_prefix_dropped)

        # -- the caller passes back the remainder it was given when it continues the same text --
        if s is not self._last_remainder:
            self._text, self._blocks, self._offset, self._unmapped = s, {}, 0, 0
        text, blocks, offset, unmapped = self._text, self._blocks, self._offset, self._unmapped

        self._kept_len = -1
        fragment, remainder = self._split(s, prefix_len, on_prefix_dropped=on_prefix_dropped)
        self._text, self._blocks, self._last_remainder = text, blocks, None
        if not remainder or not 0 <= self._kept_len <= min(len(s), len(remainder)):
            return fragment, remainder

        # -- the split recorded which suffix of `s` ends the remainder, so no search is needed --
        source = len(s) - self._kept_len
        start = len(remainder) - self._kept_len
        if source < unmapped:
            # -- part of the remainder comes from the unmapped tail of `s` --
            self._offset = offset
            self._unmapped = start + unmapped - source
        else:
            self._offset = offset + source - unmapped
            self._unmapped = start
        self._last_remainder = remainder
        return fragment, remainder

    def _split(
        self,
        s: str,
        prefix_len: int = 0,
        *,
        on_prefix_dropped: Callable[[], None] | None = None,
    ) -> tuple[str, str]:
        """Return pair of strings split from `s` on the best match of configured patterns.

        The first string is the split, the second is the remainder of the string. The split string
        will never be longer than `maxlen` (in characters or tokens depending on mode). The
        separators are tried in order until a match is found. The last separator is "" which matches
        between any two characters so there will always be a split.

        The separator is removed and does not appear in the split or remainder.

        An `s` that is already less than the maximum length is returned unchanged with no remainder.
        This allows this function to be called repeatedly with the remainder until it is consumed
        and returns a remainder of "".

        `on_prefix_dropped`, when supplied, is called only when the synthetic prefix is discarded.
        This lets the caller discard that prefix's time provenance without comparing text values.
        """
        maxlen = self._opts.hard_max

        # -- for token counting, use the measurement abstraction for size check --
        if self._opts.use_token_counting:
            if self._fits_token_budget(s):
                self._kept_len = 0
                return s, ""
            # A carried prefix that alone pushes the source over the window is dropped: the source
            # goes out whole, like a table that fits the window on its own (`_TableChunker`).
            # Under token counting the prefix is `overlap` tokens, not the few it was as characters.
            if prefix_len and self._fits_token_budget(s[prefix_len:]):
                if on_prefix_dropped is not None:
                    on_prefix_dropped()
                return s[prefix_len:], ""
            fragment, remainder = self._split_by_tokens(s)
            # The synthetic inter-chunk prefix must not be the only text in the first split.
            # Retry with the source alone; split-only overlap still applies to that retry.
            if prefix_len and len(fragment) <= prefix_len:
                if on_prefix_dropped is not None:
                    on_prefix_dropped()
                return self(s[prefix_len:])
            return fragment, remainder

        # -- character-based splitting (original logic) --
        if len(s) <= maxlen:
            self._kept_len = 0
            return s, ""

        if self._split_on_sentences:
            # -- the split must extend beyond any carried prefix or overlap to make progress --
            min_end = max(prefix_len, self._opts.overlap)
            for end in self._iter_sentence_ends(min_end, maxlen):
                return self._split_after_sentence(s, end, self._char_overlap_tail)

        for p, sep_len in self._patterns:
            # -- length of separator must be added to include that separator when it happens to be
            # -- located exactly at maxlen. Otherwise the search-from-end regex won't find it.
            fragment, remainder = self._split_from_maxlen(p, sep_len, s)
            if (
                # -- no available split with this separator --
                not fragment
                # -- the first split must include text beyond a carried prefix --
                or (prefix_len and len(fragment) <= prefix_len)
                # -- split did not progress, consuming part of the string --
                or len(remainder) >= len(s)
            ):
                continue
            return fragment.rstrip(), remainder.lstrip()

        # -- the terminal "" pattern is not actually executed via regex since its implementation is
        # -- trivial and provides a hard back-stop here in this method. No separator is used between
        # -- tail and remainder on arb-char split.
        # The prefix and separator are synthetic. Drop them when they leave no room for source
        # text; otherwise a hard split can emit only the carried overlap.
        if prefix_len and len(s[:maxlen].rstrip()) <= prefix_len:
            if on_prefix_dropped is not None:
                on_prefix_dropped()
            if self._split_on_sentences:
                # -- the prefix is dropped from the front of the string being split --
                mapped = max(0, prefix_len - self._unmapped)
                self._offset += mapped
                self._unmapped = max(0, self._unmapped - prefix_len)
            return self._split(s[prefix_len:])
        return s[:maxlen].rstrip(), self._kept(s[maxlen - self._opts.overlap :].lstrip())

    def _fits_token_budget(self, s: str) -> bool:
        """True when `s` fits within the configured token budget.

        Doubling prefixes of `s` are measured before the whole string, and the whole `s` is
        measured only when every probe fits or when the character-length bound leaves a whole
        measurement possible. A text-only table routes its complete flattened text through here,
        which made this check quadratic when the whole remainder was processed for every chunk;
        both probes and the bound keep per-call work independent of the suffix length.

        Token counts are not monotone in prefix length -- truncating a run can make the prefix
        tokenize to one more token than the completed run (``'0' * 15`` is two GPT-2 tokens but
        ``'0' * 16`` is one). A prefix overflow therefore does not reject `s` by itself: token
        counting is done on the whole string unless the character-length bound already exceeds
        the budget, in which case no unread suffix can bring the count under. The bound needs no
        encoding of the suffix, so it stays consistent with the tokenizer's accepted input
        (e.g. lone surrogate code units) and linear in the suffix length.
        """
        maxlen = self._opts.hard_max
        measure = self._opts.measure
        token_counter = self._opts.token_counter
        n = len(s)
        end = min(n, 256)

        while True:
            if measure(s[:end]) > maxlen:
                if end == n:
                    return False
                # -- conservative rejection that does not touch the unread suffix: each --
                # -- character occupies at least one byte and a token covers at most --
                # -- `max_token_bytes` of them, so this floor holds for the whole string -- #
                # -- without encoding it (a text-only table re-splits a barely shorter -- #
                # -- suffix per chunk, so encoding the suffix here is quadratic) -- #
                assert token_counter is not None  # token mode is the only caller
                self._max_token_chars = maxlen * token_counter.max_token_bytes
                if n > self._max_token_chars:
                    return False
                return measure(s) <= maxlen
            if end == n:
                return True
            end = min(n, 2 * end)

    def _measure_token_candidate(self, text: str) -> int:
        """Count a split candidate, returning an over-budget value for impossible fits.

        A probe just past a long whitespace run can turn previously trimmed whitespace into
        internal text. Reuse the bound from `_fits_token_budget` on the actual candidate,
        without forcing a vocabulary scan for small inputs.
        """
        if self._max_token_chars is not None and len(text) > self._max_token_chars:
            return self._opts.hard_max + 1
        return self._opts.measure(text)

    def _split_by_tokens(self, s: str) -> tuple[str, str]:
        """Split text `s` on a separator boundary while respecting token limits.

        Tries each separator in order of preference, looking for the rightmost split position
        that keeps the fragment under the token limit. Falls back to splitting on whitespace
        boundaries if no separator works.
        """
        maxlen = self._opts.hard_max
        overlap = self._opts.overlap
        measure = self._opts.measure
        if self._max_token_chars is not None and len(s) > self._max_token_chars:
            measure = self._measure_token_candidate

        # -- bound the prospective chunk window: the last prefix position probed as fitting,
        # -- padded by a short margin so partial-token effects cannot hide a fitting candidate
        # -- just beyond it. The separator search is restricted to this window; without it a
        # -- separator-dense string makes the search quadratic in its length (a text-only table
        # -- routes its whole flattened text through here when HTML is disabled).
        window_end = self._token_window_end(s, maxlen, measure)
        search_end = min(len(s), window_end + 16)

        if self._split_on_sentences:
            for end in self._iter_sentence_ends(0, search_end):
                fragment_tokens = measure(s[:end])
                if fragment_tokens > maxlen:
                    continue
                # -- a sentence wholly covered by overlap cannot make progress, nor can any --
                # -- earlier one --
                if fragment_tokens <= overlap:
                    break
                fragment, remainder = self._split_after_sentence(
                    s, end, lambda text: self._get_token_overlap_tail(text, overlap)
                )
                if len(remainder) < len(s):
                    return fragment, remainder

        # -- try each separator in order of preference --
        for pattern, sep_len in self._patterns:
            # -- candidates inside one whitespace run all trim to the same fragment and --
            # -- lstrip to the same remainder; evaluate the run once and skip the rest -- #
            skip_from = -1
            # -- note: the (?r) flag makes finditer return matches right-to-left; the endpos
            # -- restriction means only candidates inside the token window are visited --
            for match in pattern.finditer(s, 0, min(len(s), search_end + sep_len)):
                match_start, match_end = match.span()
                if skip_from >= 0 and match_start >= skip_from:
                    continue
                fragment = self._trimmed_prefix(s, match_start)
                fragment_tokens = measure(fragment)
                # -- a prefix wholly covered by overlap cannot make progress -- #
                if (
                    fragment
                    and fragment_tokens <= maxlen
                    and (overlap == 0 or fragment_tokens > overlap)
                ):
                    raw_remainder = self._kept(s[match_end:].lstrip())
                    # -- add overlap if configured --
                    if overlap > 0:
                        # -- token-based overlap: find tail with ~overlap tokens --
                        tail = self._get_token_overlap_tail(fragment, overlap)
                        overlapped_remainder = (
                            (tail + " " + raw_remainder) if tail else raw_remainder
                        )
                        if len(overlapped_remainder) < len(s):
                            return fragment, overlapped_remainder
                    elif len(raw_remainder) < len(s):
                        return fragment, raw_remainder
                # -- every separator in this whitespace run produces the same fragment and --
                # -- remainder, so the next candidate can start left of the whole run -- #
                run_start = match_start
                while run_start > 0 and s[run_start - 1].isspace():
                    run_start -= 1
                skip_from = run_start

        # -- fallback: split on a whitespace boundary near the end of the token window --
        # -- Position zero cannot make progress. If even the first code point exceeds the token
        # -- budget, `_token_window_end()` retains `1` and tolerates that indivisible overflow.
        best_pos = window_end

        # -- Try whitespace positions right-to-left, but evaluate each whitespace run once: --
        # -- above position zero every position in a run emits the same candidate (`rstrip` -- #
        # -- removes the whole trailing run), and slicing a prefix per position makes this -- #
        # -- scan quadratic on a long indentation run. A run starting at position zero is the -- #
        # -- one exception: its prefixes are all whitespace, which `_emitted_prefix` keeps as -- #
        # -- content, so each position there emits a different candidate and is visited one -- #
        # -- at a time (the window probe keeps their count small, since an all-whitespace -- #
        # -- prefix is never stripped and overflows within a short length) -- #
        split_pos = best_pos
        i = min(best_pos, len(s) - 1)
        while i > 0:
            if not s[i].isspace():
                i -= 1
                continue
            cand_fragment = self._emitted_prefix(s, i)
            measure_value = measure(cand_fragment)
            if cand_fragment and measure_value > 0 and (overlap == 0 or measure_value > overlap):
                split_pos = i
                break
            run_start = i
            while run_start > 0 and s[run_start - 1].isspace():
                run_start -= 1
            if run_start > 0:
                i = run_start - 1
            else:
                i -= 1

        # -- ensure the fragment still fits after whitespace adjustment --
        fragment = self._emitted_prefix(s, split_pos)
        if not fragment or measure(fragment) > maxlen:
            fragment = self._emitted_prefix(s, best_pos)
            split_pos = best_pos

        if not fragment:
            fragment = s[: max(1, best_pos)]
            split_pos = len(fragment)

        is_whitespace_split = split_pos < len(s) and s[split_pos].isspace()
        # -- A trailing whitespace run is trimmed from the fragment, so the cut has --
        # -- whitespace on the left even when the next source character is not space -- #
        left_trimmed = split_pos > len(fragment)
        # -- A whitespace-only fragment is content here (long code indentation), not a -- #
        # -- separator, so the rest of that whitespace must stay in the remainder. -- #
        if is_whitespace_split and fragment.strip():
            raw_remainder = self._kept(s[split_pos:].lstrip())
        else:
            raw_remainder = self._kept(s[split_pos:])

        if overlap > 0 and fragment:
            tail = self._get_token_overlap_tail(fragment, overlap)
            # -- do not fuse words across whitespace the split discarded on either side -- #
            sep = " " if (is_whitespace_split or left_trimmed) else ""
            overlapped_remainder = (tail + sep + raw_remainder) if tail else raw_remainder
            if len(overlapped_remainder) < len(s):
                return fragment, overlapped_remainder

        # -- progress guarantee: remainder must strictly consume content from s --
        remainder = raw_remainder
        if len(remainder) >= len(s):
            # -- fallback to hard back-stop: consume at least one character --
            remainder = self._kept(s[max(1, split_pos) :])

        return fragment, remainder

    def _split_after_sentence(
        self, s: str, end: int, get_tail: Callable[[str], str]
    ) -> tuple[str, str]:
        """Return (split, remainder) pair for `s` where `end` is the end of a sentence.

        No text is removed other than whitespace following the sentence.
        """
        fragment, rest = s[:end], s[end:]
        kept = self._kept(rest.lstrip())
        tail = get_tail(fragment) if self._opts.overlap else ""
        if not tail:
            return fragment, kept
        # -- sentences in e.g. Chinese are not separated by whitespace, so don't introduce any --
        separator = " " if rest[:1].isspace() else ""
        return fragment, tail + separator + kept

    def _kept(self, suffix: str) -> str:
        """Record that `suffix`, an unchanged suffix of the string being split, ends the remainder.

        Every remainder is an optional overlap tail and separator followed by such a suffix. This
        tells `__call__()` where the remainder lies in the element text without searching for it.
        """
        self._kept_len = len(suffix)
        return suffix

    def _char_overlap_tail(self, fragment: str) -> str:
        """Last characters of `fragment` to repeat, leaving room for a one-character separator."""
        tail_len = self._opts.overlap - 1
        return fragment[-tail_len:].lstrip() if tail_len > 0 else ""

    def _iter_sentence_ends(self, min_end: int, max_end: int) -> Iterator[int]:
        """Generate each position in the string being split where a sentence ends, last one first.

        Only positions where `min_end < position <= max_end` are generated, and none farther than
        `SENTENCE_LOOKBACK_MAX_CHARS` before `max_end`.

        Sentence detection is much slower than a regex, so sentence ends are found once for each
        block of the element's text and reused for every chunk split from it. The sentence model
        therefore examines each part of the text about once, however small the chunks are.
        """
        offset, unmapped = self._offset, self._unmapped
        # -- an end inside an overlap tail, or right after it, cannot make progress --
        low = max(min_end, unmapped) - unmapped + offset
        high = max_end - unmapped + offset
        if high <= low:
            return
        stop = max(low, high - SENTENCE_LOOKBACK_MAX_CHARS)
        block = (high - 1) // SENTENCE_BLOCK_CHARS
        while block >= 0 and (block + 1) * SENTENCE_BLOCK_CHARS > stop:
            for end in reversed(self._sentence_ends_in_block(block)):
                if stop < end <= high:
                    yield end - offset + unmapped
            block -= 1

    def _sentence_ends_in_block(self, block: int) -> list[int]:
        """Sentence ends in `._text` that are after the start of `block` and not after its end."""
        ends = self._blocks.get(block)
        if ends is not None:
            return ends

        # -- deferred because this loads spaCy, which chunking doesn't otherwise require --
        from unstructured.nlp.tokenize import sentence_ends

        text = self._text
        block_start = block * SENTENCE_BLOCK_CHARS
        block_end = block_start + SENTENCE_BLOCK_CHARS
        start = max(0, block_start - SENTENCE_BLOCK_CONTEXT_CHARS)
        if start > 0:
            # -- start at a word rather than in the middle of one, when words have spaces --
            next_space = text.find(" ", start, block_start)
            start = start if next_space == -1 else next_space + 1
        # -- text after the block is needed to tell "U.S. Steel" from the end of a sentence --
        window = text[start : block_end + SENTENCE_LOOKAHEAD_CHARS]
        ends = [
            start + offset
            for offset in sentence_ends(window)
            if block_start < start + offset <= block_end
        ]
        self._blocks[block] = ends
        return ends

    def _token_window_end(self, s: str, maxlen: int, measure: Callable[[str], int]) -> int:
        """Last prefix length probed as fitting within `maxlen` tokens, at least 1.

        1 is the minimum so position zero cannot cause a non-progressing split; when even
        `s[:1]` exceeds the budget, `1` is returned and that indivisible overflow is tolerated,
        matching the fallback in `_split_by_tokens()`.

        Probes by doubling, then binary search, so the number of tokenizer calls is logarithmic
        in `len(s)`. Prefix token counts are not strictly monotone in prefix length (a trailing
        partial word can tokenize into more tokens than the completed word), so this is a
        consistent approximation like the fallback's; callers pad it by a short margin before
        bounding a search so a fitting candidate just beyond the probe cannot be lost.

        Each probe measures the text a split there would actually emit (see `_emitted_prefix`),
        not the raw slice. Measuring a raw leading-whitespace prefix as `""` would let the window
        grow across a long indentation run and make the fallback scan quadratic.
        """
        n = len(s)
        low, high = 1, 1

        # -- exponential probe: find a prefix length whose emitted text overflows the budget --
        while high < n:
            high = min(n, max(2 * high, 256))
            if measure(self._emitted_prefix(s, high)) > maxlen:
                break
            low = high

        if low == n:
            return n

        # -- refine between the last fitting length and the first overflowing one --
        while high - low > 1:
            mid = (low + high) // 2
            if measure(self._emitted_prefix(s, mid)) <= maxlen:
                low = mid
            else:
                high = mid

        return low

    @staticmethod
    def _trimmed_prefix(s: str, end: int) -> str:
        """Text before `end` after the trailing whitespace every split removes."""
        return s[:end].rstrip()

    @staticmethod
    def _emitted_prefix(s: str, end: int) -> str:
        """Text a split at `end` would emit before whitespace trimming.

        Splits strip trailing whitespace, but a prefix made only of whitespace must not become
        an empty chunk: long code indentation is content and is emitted as-is. No prefix of a
        non-empty string is empty, which keeps splits making progress.
        """
        return _TextSplitter._trimmed_prefix(s, end) or s[:end]

    @staticmethod
    def _whole_word_starts(text: str, start: int) -> list[int]:
        """Character positions from `start` where a whole-word tail of `text` may begin.

        A word begins after whitespace. A script that writes no spaces between words (Chinese,
        Japanese, Thai and similar) has no such position but the start of the text, which left
        the overlap between chunks of such text empty. Tokenizers split those scripts at
        character boundaries, so there every character that is not a combining mark is a start,
        and so is the character after such a run. A spaced script keeps its whole words: an
        unbroken identifier has no inner start and hands on nothing, as before.
        """
        starts = {
            pos
            for pos in range(start, len(text))
            if not text[pos].isspace() and (pos == 0 or text[pos - 1].isspace())
        }
        for run in _UNSPACED_SCRIPT_RUN.finditer(text, start):
            for pos in range(max(start, run.start()), min(len(text), run.end() + 1)):
                if not text[pos].isspace() and not _COMBINING_MARK.fullmatch(text[pos]):
                    starts.add(pos)
        # A non-mark character can still be inside a grapheme, for example after a Myanmar
        # virama. Never carry a suffix that begins in the middle of a displayed character.
        grapheme_starts = set()
        # A combining mark can extend an unspaced-script run to the end of its grapheme.
        # Offer the position after that grapheme, not the mark inside it.
        for match in regex.finditer(r"\X", text):
            if match.start() in starts:
                grapheme_starts.add(match.start())
            end = match.end()
            if (
                start <= end < len(text)
                and not text[end].isspace()
                and _UNSPACED_SCRIPT_RUN.search(match.group())
            ):
                grapheme_starts.add(end)
        return sorted(grapheme_starts)

    def _get_token_overlap_tail(
        self, text: str, target_tokens: int, *, allow_partial_word: bool = True
    ) -> str:
        """Extract tail of text containing approximately `target_tokens` tokens.

        Uses binary search to find the character position from which the tail contains
        approximately the specified number of tokens. Adjusts to word boundaries to avoid
        splitting words: a word starts after whitespace, or at any character of a script that
        writes no spaces between words. When `allow_partial_word` is false, returns an empty
        string rather than slicing a final word that cannot fit the requested overlap.
        """
        measure = self._opts.measure

        if not allow_partial_word:
            text = text.rstrip()
            if not text:
                return ""
            token_counter = self._opts.token_counter
            assert token_counter is not None
            # -- a fitting suffix cannot extend beyond this character window --
            start = max(0, len(text) - target_tokens * token_counter.max_token_bytes)
            word_starts = self._whole_word_starts(text, start)
            # -- A word can cost more at the start of a suffix than inside it. For example,
            # -- "wonderful" costs three cl100k_base tokens but "a wonderful" costs two. Don't
            # -- discard earlier starts if the suffix fits with its preceding whitespace.
            low, high = 0, len(word_starts)
            while low < high:
                mid = (low + high) // 2
                pos = word_starts[mid]
                if measure(text[pos:]) <= target_tokens or (
                    mid > 0 and measure(text[pos - 1 :]) <= target_tokens
                ):
                    high = mid
                else:
                    low = mid + 1
            # -- Only accept a tail that fits as emitted, without the leading whitespace. --
            for index in range(low, len(word_starts)):
                tail = text[word_starts[index] :]
                if measure(tail) <= target_tokens:
                    return tail
            return ""

        # -- if the entire text has fewer tokens than target, return all of it --
        if measure(text) <= target_tokens:
            return text.strip()

        # -- binary search to find the character position that yields ~target_tokens --
        low, high = 0, len(text)

        while low < high:
            mid = (low + high) // 2
            tail = text[mid:]
            token_count = measure(tail)
            if token_count > target_tokens:
                low = mid + 1
            else:
                high = mid

        # -- Only skip a partial word. A fitting tail can start exactly after whitespace. --
        pos = low
        if pos > 0 and not text[pos - 1].isspace():
            while pos < len(text) and not text[pos].isspace():
                pos += 1
        while pos < len(text) and text[pos].isspace():
            pos += 1

        # -- if we've moved too far, fall back to just stripping leading whitespace --
        if pos >= len(text):
            return text[low:].lstrip()

        return text[pos:]

    @cached_property
    def _patterns(self) -> tuple[tuple[regex.Pattern[str], int], ...]:
        """Sequence of (pattern, len) pairs to match against.

        Patterns appear in order of preference, those following are "fall-back" patterns to be used
        if no match of a prior pattern is found.

        NOTE these regexes search *from the end of the string*, which is what the "(?r)" bit
        specifies. This is much more efficient than starting at the beginning of the string which
        could result in hundreds of matches before the desired one.
        """
        separators = self._opts.text_splitting_separators
        return tuple((regex.compile(f"(?r){sep}"), len(sep)) for sep in separators)

    def _split_from_maxlen(
        self, pattern: regex.Pattern[str], sep_len: int, s: str
    ) -> tuple[str, str]:
        """Return (split, remainder) pair split from `s` on the right-most match before `maxlen`.

        Returns `"", s` if no suitable match was found. Also returns `"", s` if splitting on this
        separator produces a split shorter than the required overlap (which would produce an
        infinite loop).

        `split` will never be longer than `maxlen` and there is no longer split available using
        `pattern`.

        The separator is removed and does not appear in either the split or remainder.
        """
        maxlen, overlap = self._opts.hard_max, self._opts.overlap

        # -- A split not longer than overlap will not progress (infinite loop). On the right side,
        # -- need to extend search range to include a separator located exactly at maxlen.
        match = pattern.search(s, pos=overlap + 1, endpos=maxlen + sep_len)
        if match is None:
            return "", s

        # -- characterize match location
        match_start, match_end = match.span()
        # -- matched separator is replaced by single-space in overlap string --
        separator = " "

        # -- in multi-space situation, fragment may have trailing whitespace because match is from
        # -- right to left
        fragment = s[:match_start].rstrip()
        # -- remainder can have leading space when match is on "\n" followed by spaces --
        raw_remainder = self._kept(s[match_end:].lstrip())

        if overlap <= len(separator):
            return fragment, raw_remainder

        # -- compute overlap --
        tail_len = overlap - len(separator)
        tail = fragment[-tail_len:].lstrip()
        overlapped_remainder = tail + separator + raw_remainder
        return fragment, overlapped_remainder


class _CellAccumulator:
    """Incrementally build `<table>` fragment cell-by-cell to maximally fill chunking window.

    Accumulate cells until chunking window is filled, then generate the text and HTML for the
    subtable composed of all those rows that fit in the window.
    """

    def __init__(self, maxlen: int, measure: Callable[[str], int] = len):
        self._maxlen = maxlen
        self._measure = measure
        self._cells: list[HtmlCell] = []
        self._empty_cell_count = 0
        self._text = ""
        self._text_len = self._measure("")
        self._pending_cell: HtmlCell | None = None
        self._pending_text = ""
        self._pending_text_len = self._text_len

    def add_cell(self, cell: HtmlCell) -> None:
        """Add `cell` to this accumulation. Caller is responsible for ensuring it will fit."""
        self._cells.append(cell)
        if cell.text:
            if self._pending_cell is cell:
                self._text = self._pending_text
                self._text_len = self._pending_text_len
            else:
                self._text = f"{self._text} {cell.text}" if self._text else cell.text
                self._text_len = self._measure(self._text)
        else:
            self._empty_cell_count += 1
        self._pending_cell = None

    def flush(self) -> Iterator[TextAndHtml]:
        """Generate zero-or-one (text, html) pairs for accumulated sub-sub-table."""
        if not self._cells:
            return
        text = self._text
        tds_str = "".join(c.html for c in self._cells)
        html = f"<table><tr>{tds_str}</tr></table>"
        self._cells.clear()
        self._empty_cell_count = 0
        self._text = ""
        self._text_len = self._measure("")
        self._pending_cell = None
        yield text, html

    def will_fit(self, cell: HtmlCell) -> bool:
        """True when `cell` will fit within remaining space left by accummulated cells."""
        if not cell.text:
            return self._text_len + self._empty_cell_count + 1 <= self._maxlen
        if self._pending_cell is cell:
            return self._pending_text_len + self._empty_cell_count <= self._maxlen
        candidate_text = f"{self._text} {cell.text}" if self._text else cell.text
        self._pending_cell = cell
        self._pending_text = candidate_text
        self._pending_text_len = self._measure(candidate_text)
        return self._pending_text_len + self._empty_cell_count <= self._maxlen


class _RowAccumulator:
    """Maybe `SubtableAccumulator`.

    Accumulate rows until chunking window is filled, then generate the text and HTML for the
    subtable composed of all those rows that fit in the window.
    """

    def __init__(self, maxlen: int, measure: Callable[[str], int] = len):
        self._maxlen = maxlen
        self._measure = measure
        self._rows: list[HtmlRow] = []
        self._bounds: list[int | None] = []
        self._row_text_len = 0
        self._has_clipped_group = False

    def add_rows(
        self,
        rows: Sequence[HtmlRow],
        bounds: Sequence[int | None] | None = None,
        is_clipped: bool = False,
    ) -> None:
        """Add `rows` (a rowspan-bound group, possibly of length 1) to this accumulation.

        `bounds` is `rows`' own per-row safe-rowspan-bound (see `_iter_rowspan_bound_row_groups`),
        carried so `flush()` can rewrite an overreaching cell's `rowspan` to match; `None` means no
        bound applies and every declared span is trusted as-is. `is_clipped` marks whether the
        group's far edge was clipped by its own row-group boundary; once set for this accumulation
        it stays set (see `crosses_a_row_group_unsafely_if_extended`).

        Caller is responsible for ensuring the group will fit.
        """
        self._rows.extend(rows)
        self._bounds.extend(bounds if bounds is not None else (None,) * len(rows))
        self._row_text_len += self._measured_rows_text_len(rows)
        self._has_clipped_group = self._has_clipped_group or is_clipped

    def flush(self) -> Iterator[TextAndHtml]:
        """Generate zero-or-one (text, html) pairs for accumulated sub-table."""
        if not self._rows:
            return
        text = " ".join(self._iter_cell_texts())
        trs_str = "".join(
            row.html_clipped_to_rows(bound)
            if bound is not None and (row.max_rowspan is None or row.max_rowspan > bound)
            else row.html
            for row, bound in zip(self._rows, self._bounds)
        )
        html = f"<table>{trs_str}</table>"
        self._rows.clear()
        self._bounds.clear()
        self._row_text_len = 0
        self._has_clipped_group = False
        yield text, html

    def will_fit(self, rows: Sequence[HtmlRow]) -> bool:
        """True when `rows` (a rowspan-bound group) will fit in space left by accumulated rows."""
        return self._remaining_space >= self._measured_rows_text_len(rows)

    @property
    def last_row_group_key(self) -> object | None:
        """Row-group identity of the most recently accumulated row, `None` if empty."""
        return self._rows[-1].row_group_key if self._rows else None

    @property
    def crosses_a_row_group_unsafely_if_extended(self) -> bool:
        """True when appending a row from a different row-group would blend unrelated content.

        A semantic boundary, not a correctness one -- `flush()`'s bounds-based rewrite already
        guarantees column placement can't corrupt. Only true once a clipped group (one whose far
        edge didn't reflect its span's literal declared value) has been accumulated; an unclipped
        span is safe to extend across a row-group boundary, since its literal value already stops
        at the right row regardless of what follows.
        """
        return self._has_clipped_group

    def _iter_cell_texts(self) -> Iterator[str]:
        """Generate contents of each row cell as a separate string.

        A cell that is empty or contains only whitespace does not generate a string.
        """
        for r in self._rows:
            yield from r.iter_cell_texts()

    @property
    def _remaining_space(self) -> int:
        """Number of chunk-size units remaining for accumulated row text."""
        # -- separators are one space (" ") at the end of each row's text, including last one to
        # -- account for space before prospective next row.
        separators_len = len(self._rows)
        return self._maxlen - separators_len - self._row_text_len

    def _measured_rows_text_len(self, rows: Sequence[HtmlRow]) -> int:
        """Length of the joined cell text of `rows` in configured chunk-size units."""
        texts: list[str] = []
        for row in rows:
            texts.extend(row.iter_cell_texts())
        return self._measure(" ".join(texts))


# ================================================================================================
# PRE-CHUNK COMBINER
# ================================================================================================


class PreChunkCombiner:
    """Filters pre-chunk stream to combine small pre-chunks where possible."""

    def __init__(self, pre_chunks: Iterable[PreChunk], opts: ChunkingOptions):
        self._pre_chunks = pre_chunks
        self._opts = opts
        self._current_page_number: int | None = None
        self._current_source_document: int | None = None

    def iter_combined_pre_chunks(self) -> Iterator[PreChunk]:
        """Generate pre-chunk objects, combining `PreChunk` objects when they'll fit in window."""
        accum = _PreChunkAccumulator(self._opts)
        token_overlap = self._opts.use_token_counting and self._opts.inter_chunk_overlap > 0

        for pre_chunk in self._pre_chunks:
            # -- finish accumulating pre-chunk when it's full or the next one is on a new page or
            # -- from another source document --
            is_in_new_document = self._is_in_new_source_document(pre_chunk)
            # -- page numbers restart in each source document --
            if is_in_new_document:
                self._current_page_number = None
            is_on_new_page = self._is_on_new_page(pre_chunk)
            if is_on_new_page or is_in_new_document or not accum.will_fit(pre_chunk):
                for combined in accum.flush():
                    if token_overlap and not is_in_new_document:
                        # -- the original prefix came from just the last uncombined pre-chunk --
                        pre_chunk = pre_chunk.with_overlap_from(combined)
                    yield combined
                    del combined

            accum.add_pre_chunk(pre_chunk)

        yield from accum.flush()

    def _is_on_new_page(self, pre_chunk: PreChunk) -> bool:
        """True when `pre_chunk` starts a page that must not be combined with the prior page.

        Must be called exactly once for each pre-chunk because it tracks the current page. Pages are
        tracked like `is_on_next_page()` does, such that the page-boundaries respected here are the
        ones the pre-chunker broke on: a document that starts without a page-number starts on page 1
        and a pre-chunk without a page-number continues the current page.
        """
        if self._opts.combine_across_pages:
            return False

        prior_page_number = self._current_page_number
        page_number = pre_chunk.last_page_number
        if page_number is None:
            page_number = 1 if prior_page_number is None else prior_page_number
        self._current_page_number = page_number

        return prior_page_number is not None and page_number != prior_page_number

    def _is_in_new_source_document(self, pre_chunk: PreChunk) -> bool:
        """True when `pre_chunk` is from another source document than the pre-chunk before it.

        Pre-chunks of different source documents, like an email and its attachment, are never
        combined; the chunk's metadata would attribute both to the first document. This is checked
        here rather than only in `PreChunk.can_combine()` because the character-mode accumulator
        does not call it. Must be called exactly once for each pre-chunk.
        """
        prior_source_document = self._current_source_document
        self._current_source_document = pre_chunk._source_document
        return (
            prior_source_document is not None
            and pre_chunk._source_document != prior_source_document
        )


class _PreChunkAccumulator:
    """Accumulates, measures, and combines pre-chunks.

    Used for combining pre-chunks for chunking strategies like "by-title" that can potentially
    produce undersized chunks and offer the `combine_text_under_n_chars` option.

    Provides `.add_pre_chunk()` allowing a pre-chunk to be added to the chunk and provides
    monitoring properties `.remaining_space` and `.text_length` suitable for deciding whether to add
    another pre-chunk.

    `.flush()` is used to combine the accumulated pre-chunks into a single `PreChunk` object.
    This method returns an interator that generates zero-or-one `PreChunk` objects and is used
    like so:

        yield from accum.flush()

    If no pre-chunks have been accumulated, no `PreChunk` is generated. Flushing the builder
    clears the pre-chunks it contains so it is ready to accept the next pre-chunk.
    """

    def __init__(self, opts: ChunkingOptions) -> None:
        self._opts = opts
        self._pre_chunk: PreChunk | None = None
        self._pending_elements: list[Element] = []
        self._character_length: int | None = None
        self._contains_table = False
        # -- token counts (and custom measures) are not additive across text boundaries --
        self._incremental_characters = (
            not opts.use_token_counting
            and getattr(opts.measure, "__func__", None) is ChunkingOptions.measure
        )
        self._use_incremental_characters = self._incremental_characters

    def add_pre_chunk(self, pre_chunk: PreChunk) -> None:
        """Add a pre-chunk to the accumulator for possible combination with next pre-chunk."""
        self._prepare_for(pre_chunk)
        if self._use_incremental_characters:
            if self._pre_chunk is None:
                self._pre_chunk = pre_chunk
            else:
                self._character_length = self._combined_character_length(pre_chunk)
                self._pending_elements.extend(pre_chunk._elements)
            if self._opts.isolate_table:
                self._contains_table = self._contains_table or _elements_contain_table_family(
                    pre_chunk._elements
                )
            return

        self._pre_chunk = (
            pre_chunk if self._pre_chunk is None else self._pre_chunk.combine(pre_chunk)
        )

    def flush(self) -> Iterator[PreChunk]:
        """Generate accumulated pre-chunk as a single combined pre-chunk.

        Does not generate a pre-chunk when none has been accumulated.
        """
        # -- nothing to do if no pre-chunk has been accumulated --
        if not self._pre_chunk:
            return
        # -- otherwise generate the combined pre-chunk --
        self._combine_pending_elements()
        yield self._pre_chunk
        # -- and reset the accumulator (to empty) --
        self._pre_chunk = None
        self._character_length = None
        self._contains_table = False
        self._use_incremental_characters = self._incremental_characters

    def will_fit(self, pre_chunk: PreChunk) -> bool:
        """True when there is room for `pre_chunk` in accumulator.

        An empty accumulator always has room. Otherwise there is only room when `pre_chunk` can be
        combined with any other pre-chunks in the accumulator without exceeding the combination
        limits specified for the chunking run.
        """
        # -- an empty accumulator always has room --
        if self._pre_chunk is None:
            return True

        self._prepare_for(pre_chunk)
        if self._use_incremental_characters:
            if self._opts.isolate_table and (
                self._contains_table or _elements_contain_table_family(pre_chunk._elements)
            ):
                return False
            if self._current_character_length >= self._opts.combine_text_under_n_chars:
                return False
            return self._combined_character_length(pre_chunk) <= self._opts.hard_max

        return self._pre_chunk.can_combine(pre_chunk)

    def _combine_pending_elements(self) -> None:
        """Flatten the accepted sections once, retaining the first pre-chunk's overlap state."""
        if not self._pending_elements:
            return
        assert self._pre_chunk is not None
        self._pre_chunk = self._pre_chunk.combine(
            PreChunk(
                self._pending_elements,
                overlap_prefix="",
                opts=self._opts,
                source_document=self._pre_chunk.source_document,
            )
        )
        self._pending_elements = []

    def _combined_character_length(self, pre_chunk: PreChunk) -> int:
        """Size after adding the new section's text, without its redundant overlap prefix."""
        segments = pre_chunk._iter_text_segments()
        if pre_chunk._overlap_prefix:
            next(segments)
        size = count = 0
        for segment in segments:
            size += len(segment)
            count += 1
        separator_count = max(0, count - 1) + bool(count and self._current_character_length)
        return (
            self._current_character_length + size + separator_count * len(self._opts.text_separator)
        )

    @property
    def _current_character_length(self) -> int:
        """Length of accepted text, including only the first section's overlap prefix."""
        if self._character_length is None:
            assert self._pre_chunk is not None
            self._character_length = len(self._pre_chunk._text)
        return self._character_length

    def _prepare_for(self, pre_chunk: PreChunk) -> None:
        """Keep custom pre-chunks or differing option objects on their original combine path."""
        if self._use_incremental_characters and (
            type(pre_chunk) is not PreChunk or pre_chunk._opts is not self._opts
        ):
            self._combine_pending_elements()
            self._use_incremental_characters = False


# ================================================================================================
# CHUNK BOUNDARY PREDICATES
# ------------------------------------------------------------------------------------------------
# A *boundary predicate* is a function that takes an element and returns True when the element
# represents the start of a new semantic boundary (such as section or page) to be respected in
# chunking.
#
# Some of the functions below *are* a boundary predicate and others *construct* a boundary
# predicate.
#
# These can be mixed and matched to produce different chunking behaviors like "by_title" or left
# out altogether to produce "basic-chunking" behavior.
#
# The effective lifetime of the function that produce a predicate (rather than directly being one)
# is limited to a single element-stream because these retain state (e.g. current page number) to
# determine when a semantic boundary has been crossed.
# ================================================================================================


_DocumentIdentity: TypeAlias = "tuple[int | None, str | None, str | None, str | None]"


def _source_document(element: Element) -> _DocumentIdentity | None:
    """Identify the document `element` was partitioned from, None when nothing identifies it.

    An attachment of an email (or MSG) message is identified by the attachment-id its partitioner
    marks each of its elements with, which differs for each attachment even when two attachments
    have the same file-name or none. Elements of the message body, or of any other document, are
    identified by their `file_directory` and `filename`.

    The attachment-id is transient: it is not an `ElementMetadata` field and does not survive
    `elements_to_dicts()` / `elements_from_dicts()` or JSON. After such a round trip an attachment
    is identified only by its `filename` and the `attached_to_filename` of its message, so two
    attachments of one message with the same file-name, or two without one, are the same document
    and their text can share a chunk.

    An element with no filename and no attachment marker is not identified, and it continues the
    document before it unless that was an attachment (see `is_in_next_source_document()`). So
    documents nothing tells apart can still share a chunk, as before this boundary existed:
    - two concatenated messages that have no attachments and were read without a filename;
    - two files read from unnamed file objects, or two files with the same name and no directory;
    - after `elements_to_dicts()` / `elements_from_dicts()`, an unnamed attached message of an
      unnamed message and its parent's body, or the body of a second unnamed message and the last
      attachment of the first.

    `url` is deliberately not part of the identity. It records where a document was fetched from,
    not which document an element belongs to; `partition(url=...)` sets it on every element, which
    then has no filename unless `metadata_filename` is given. So the elements of two documents
    partitioned from different URLs without `metadata_filename` are not told apart and can share a
    chunk; pass `metadata_filename` to keep them apart.
    """
    if isinstance(element, _MetadataOnlyImage):
        return element.source_document

    metadata = element.metadata
    identity = (
        attachment_identity(element),
        metadata.file_directory,
        metadata.filename,
        metadata.attached_to_filename,
    )
    if identity[0] is None and identity[2] is None and identity[3] is None:
        return None
    return identity


def is_in_next_source_document() -> BoundaryPredicate:
    """Not a predicate itself, calling this returns a predicate that triggers on each new document.

    The returned predicate is True for an element whose source document (see `_source_document()`)
    differs from that of the elements before it, as when an email's attachment follows the message
    body or another attachment. The first element never triggers.

    An element nothing identifies continues the current document, like a `PageBreak` that has no
    metadata yet. When such elements come first, like the body of an email partitioned from a file
    object without `metadata_filename`, they form an unidentified document of their own, so an
    attachment that follows still starts a new document. Such an element after an attachment's
    elements is not part of the attachment, every element of which is marked, so it also starts
    an unidentified document; that is the body of the next message when the elements of two
    messages read without a filename are concatenated. A `PageBreak` never starts a document and
    never changes the current one, whatever its metadata.
    Like `is_on_next_page()`, it keeps state for a single element-stream.
    """
    no_document_yet = object()
    current_document: _DocumentIdentity | None | object = no_document_yet

    def source_document_changed(element: Element) -> bool:
        nonlocal current_document

        # -- a PageBreak has no text of its own, so it never starts a document. Its metadata can
        # -- differ from the text around it (e.g. a filename but no file_directory when
        # -- `metadata_filename` is a bare name), so it must not change the current document --
        if isinstance(element, PageBreak):
            return False

        document = _source_document(element)
        if document is None:
            if current_document is no_document_yet:
                current_document = None
                return False
            # -- an attachment's elements are all marked, so an unidentified element after one is
            # -- not part of it; it is the body of the next message, as in
            # -- `partition_email(file=a) + partition_email(file=b)` --
            if isinstance(current_document, tuple) and current_document[0] is not None:
                current_document = None
                return True
            return False
        changed = current_document is not no_document_yet and document != current_document
        current_document = document
        return changed

    return source_document_changed


def is_on_next_page() -> BoundaryPredicate:
    """Not a predicate itself, calling this returns a predicate that triggers on each new page.

    The lifetime of the returned callable cannot extend beyond a single element-stream because it
    stores current state (current page-number) that is particular to that element stream.

    The returned predicate tracks the "current" page-number, starting at 1. An element with a
    greater page number returns True, indicating the element starts a new page boundary, and
    updates the enclosed page-number ready for the next transition.

    An element with `page_number == None` or a page-number lower than the stored value is ignored
    and returns False.

    Page tracking restarts at each new source document (see `is_in_next_source_document()`), so
    the first element of a document, like an attachment following a 3-page PDF, starts its first
    page as the first element of the stream does.
    """
    current_page_number: int = 1
    is_first: bool = True
    is_in_next_document = is_in_next_source_document()

    def page_number_incremented(element: Element) -> bool:
        nonlocal current_page_number, is_first

        page_number = element.metadata.page_number

        # -- page numbers of one document say nothing about the pages of the next --
        if is_in_next_document(element):
            is_first = True

        # -- The first element never reports a page break, it starts the first page of the
        # -- document. That page could be numbered (page_number is non-None) or not. If it is not
        # -- numbered we assign it page-number 1.
        if is_first:
            current_page_number = 1 if page_number is None else page_number
            is_first = False
            return False

        # -- An element with a `None` page-number is assumed to continue the current page. It never
        # -- updates the current-page-number because once set, the current-page-number is "sticky"
        # -- until replaced by a different explicit page-number.
        if page_number is None:
            return False

        if page_number == current_page_number:
            return False

        # -- it's possible for a page-number to decrease. We don't expect that, but if it happens
        # -- we consider it a page-break.
        current_page_number = page_number
        return True

    return page_number_incremented


def is_title(element: Element) -> bool:
    """True when `element` is a `Title` element, False otherwise."""
    return isinstance(element, Title)
