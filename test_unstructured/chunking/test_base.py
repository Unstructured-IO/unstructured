# pyright: reportPrivateUsage=false

"""Unit-test suite for the `unstructured.chunking.base` module."""

from __future__ import annotations

import html as html_stdlib
import io
import logging
import random
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any, Sequence

import pytest
from lxml.html import fragment_fromstring

import unstructured.chunking.base as chunking_base
from test_unstructured.unit_utils import Mock
from unstructured.chunking.base import (
    ChunkingOptions,
    PreChunk,
    PreChunkBuilder,
    PreChunkCombiner,
    PreChunker,
    TokenCounter,
    _ActiveSpanLedger,
    _CellAccumulator,
    _Chunker,
    _GapIndex,
    _HtmlTableSplitter,
    _OpenSpan,
    _PreChunkAccumulator,
    _RowAccumulator,
    _TableChunker,
    _TextSplitter,
    is_on_next_page,
    is_title,
)
from unstructured.chunking.basic import chunk_elements, iter_chunk_elements
from unstructured.chunking.by_page import chunk_by_page, iter_chunk_by_page
from unstructured.chunking.dispatch import reconstruct_table_from_chunks
from unstructured.chunking.title import (
    _ByTitleChunkingOptions,
    chunk_by_title,
    iter_chunks_by_title,
)
from unstructured.common.html_table import HtmlCell, HtmlRow, HtmlTable
from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import (
    CheckBox,
    CodeSnippet,
    CompositeElement,
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    Image,
    PageBreak,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.file_utils.filetype import FileType

# ================================================================================================
# CHUNKING OPTIONS
# ================================================================================================


class DescribeChunkingOptions:
    """Unit-test suite for `unstructured.chunking.base.ChunkingOptions` objects."""

    @pytest.mark.parametrize("max_characters", [0, -1, -42])
    def it_rejects_max_characters_not_greater_than_zero(self, max_characters: int):
        with pytest.raises(
            ValueError,
            match=f"'max_characters' argument must be > 0, got {max_characters}",
        ):
            ChunkingOptions(max_characters=max_characters)._validate()

    def it_does_not_complain_when_specifying_max_characters_by_itself(self):
        """Caller can specify `max_characters` arg without specifying any others.

        In particular, When `combine_text_under_n_chars` is not specified it defaults to the value
        of `max_characters`; it has no fixed default value that can be greater than `max_characters`
        and trigger an exception.
        """
        try:
            ChunkingOptions(max_characters=50)._validate()
        except ValueError:
            pytest.fail("did not accept `max_characters` as option by itself")

    @pytest.mark.parametrize(
        ("combine_text_under_n_chars", "expected_value"), [(None, 0), (42, 42)]
    )
    def it_accepts_combine_text_under_n_chars_in_constructor_but_defaults_to_no_combining(
        self, combine_text_under_n_chars: int | None, expected_value: int
    ):
        """Subclasses can store `combine_text_under_n_chars` but must validate and enable it.

        The `combine_text_under_n_chars` option is not used by all chunkers and its behavior can
        differ between subtypes. It is present in and stored by the contructur but it defaults to
        `0` (no pre-chunk combining) and must be overridden by subclasses to give it the desired
        behavior.
        """
        opts = ChunkingOptions(combine_text_under_n_chars=combine_text_under_n_chars)
        assert opts.combine_text_under_n_chars == expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"include_orig_elements": True}, True),
            ({"include_orig_elements": False}, False),
            ({"include_orig_elements": None}, True),
            ({}, True),
        ],
    )
    def it_knows_whether_to_include_orig_elements_in_the_chunk_metadata(
        self, kwargs: dict[str, Any], expected_value: bool
    ):
        assert ChunkingOptions(**kwargs).include_orig_elements is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"repeat_table_headers": True}, True),
            ({"repeat_table_headers": False}, False),
            ({"repeat_table_headers": None}, True),
            ({}, True),
        ],
    )
    def it_knows_whether_to_repeat_table_headers_by_default(
        self, kwargs: dict[str, Any], expected_value: bool
    ):
        assert ChunkingOptions(**kwargs).repeat_table_headers is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"skip_table_chunking": True}, True),
            ({"skip_table_chunking": False}, False),
            ({"skip_table_chunking": None}, False),
            ({}, False),
        ],
    )
    def it_knows_whether_to_skip_table_chunking(self, kwargs: dict[str, Any], expected_value: bool):
        assert ChunkingOptions(**kwargs).skip_table_chunking is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"isolate_table": True}, True),
            ({"isolate_table": False}, False),
            ({"isolate_table": None}, True),
            ({}, True),
        ],
    )
    def it_knows_whether_to_isolate_table(self, kwargs: dict[str, Any], expected_value: bool):
        assert ChunkingOptions(**kwargs).isolate_table is expected_value

    @pytest.mark.parametrize(
        ("skip", "isolate"),
        [
            (True, False),
            (1, 0),
            (True, 0),
            (1, False),
        ],
    )
    def it_rejects_skip_table_chunking_when_isolation_is_disabled(self, skip: Any, isolate: Any):
        with pytest.raises(
            ValueError,
            match="'skip_table_chunking=True' requires 'isolate_table=True'",
        ):
            ChunkingOptions(skip_table_chunking=skip, isolate_table=isolate)._validate()

    @pytest.mark.parametrize("n_chars", [-1, -42])
    def it_rejects_new_after_n_chars_for_n_less_than_zero(self, n_chars: int):
        with pytest.raises(
            ValueError,
            match=f"'new_after_n_chars' argument must be >= 0, got {n_chars}",
        ):
            ChunkingOptions(new_after_n_chars=n_chars)._validate()

    @pytest.mark.parametrize("overlap", [-1, -5])
    def it_rejects_overlap_for_n_less_than_zero(self, overlap: int):
        """A negative `overlap` silently corrupts chunk text, so reject it at validation.

        On the character-split path `_TextSplitter.__call__` computes the remainder as
        `s[maxlen - overlap:]`, so a negative overlap starts the remainder *after* the end of the
        fragment and drops that many characters of the document at every split boundary. With
        `overlap_all=True`, `PreChunk.overlap_tail` computes `self._text[-overlap:]`, which for a
        negative overlap is a forward slice that repeats nearly the whole chunk in the next one.
        """
        with pytest.raises(
            ValueError,
            match=f"'overlap' argument must be >= 0, got {overlap}",
        ):
            ChunkingOptions(overlap=overlap)._validate()

    def it_rejects_overlap_not_less_than_max_characters(self):
        with pytest.raises(
            ValueError,
            match="'overlap' argument must be less than `max_characters`, got 300 >= 200",
        ):
            ChunkingOptions(max_characters=200, overlap=300)._validate()

    def it_does_not_complain_when_specifying_new_after_n_chars_by_itself(self):
        """Caller can specify `new_after_n_chars` arg without specifying any other options."""
        opts = ChunkingOptions(new_after_n_chars=200)
        try:
            opts._validate()
        except ValueError:
            pytest.fail("did not accept `new_after_n_chars` as option by itself")

        assert opts.soft_max == 200

    def it_accepts_0_for_new_after_n_chars_to_put_each_element_into_its_own_chunk(self):
        """Specifying `new_after_n_chars=0` places each element into its own pre-chunk.

        This puts each element into its own chunk, although long chunks are still split.
        """
        opts = ChunkingOptions(new_after_n_chars=0)
        opts._validate()

        assert opts.soft_max == 0

    def it_silently_accepts_new_after_n_chars_greater_than_maxchars(self):
        """`new_after_n_chars` > `max_characters` doesn't affect chunking behavior.

        So rather than raising an exception or warning, we just cap that value at `max_characters`
        which is the behavioral equivalent.
        """
        opts = ChunkingOptions(max_characters=444, new_after_n_chars=555)
        try:
            opts._validate()
        except ValueError:
            pytest.fail("did not accept `new_after_n_chars` greater than `max_characters`")

        assert opts.soft_max == 444

    def it_knows_how_much_overlap_to_apply_to_split_chunks(self):
        assert ChunkingOptions(overlap=10).overlap == 10

    def and_it_uses_the_same_value_for_inter_chunk_overlap_when_asked_to_overlap_all_chunks(self):
        assert ChunkingOptions(overlap=10, overlap_all=True).inter_chunk_overlap == 10

    def but_it_does_not_overlap_pre_chunks_by_default(self):
        assert ChunkingOptions(overlap=10).inter_chunk_overlap == 0

    def it_knows_the_text_separator_string(self):
        assert ChunkingOptions().text_separator == "\n\n"

    # -- Token-based chunking tests --

    def it_rejects_max_tokens_and_max_characters_together(self):
        with pytest.raises(
            ValueError,
            match="'max_tokens' and 'max_characters' are mutually exclusive",
        ):
            ChunkingOptions(max_tokens=100, max_characters=500)._validate()

    def it_rejects_max_tokens_without_tokenizer(self):
        with pytest.raises(
            ValueError,
            match="'tokenizer' is required when using 'max_tokens'",
        ):
            ChunkingOptions(max_tokens=100)._validate()

    def it_rejects_max_tokens_with_an_empty_tokenizer(self):
        """An empty tokenizer is not `None`, so it would otherwise slip past that check.

        `token_counter` is `None` for any falsey tokenizer, which sends `measure()` down the
        character-counting path -- silently enforcing `max_tokens` as a count of characters.
        """
        with pytest.raises(
            ValueError,
            match="'tokenizer' is required when using 'max_tokens'",
        ):
            ChunkingOptions(max_tokens=100, tokenizer="")._validate()

    @pytest.mark.parametrize("max_tokens", [0, -1, -42])
    def it_rejects_max_tokens_not_greater_than_zero(self, max_tokens: int):
        with pytest.raises(
            ValueError,
            match=f"'max_tokens' argument must be > 0, got {max_tokens}",
        ):
            ChunkingOptions(max_tokens=max_tokens, tokenizer="cl100k_base")._validate()

    def it_rejects_new_after_n_tokens_without_max_tokens(self):
        with pytest.raises(
            ValueError,
            match="'new_after_n_tokens' requires 'max_tokens' to be specified",
        ):
            ChunkingOptions(new_after_n_tokens=50)._validate()

    @pytest.mark.parametrize("n_tokens", [-1, -42])
    def it_rejects_new_after_n_tokens_for_n_less_than_zero(self, n_tokens: int):
        with pytest.raises(
            ValueError,
            match=f"'new_after_n_tokens' argument must be >= 0, got {n_tokens}",
        ):
            ChunkingOptions(
                max_tokens=100, new_after_n_tokens=n_tokens, tokenizer="cl100k_base"
            )._validate()

    def it_knows_when_token_counting_is_enabled(self):
        opts_char = ChunkingOptions(max_characters=500)
        opts_token = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        assert opts_char.use_token_counting is False
        assert opts_token.use_token_counting is True

    def it_returns_hard_max_in_tokens_when_token_counting_is_enabled(self):
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        assert opts.hard_max == 100

    def it_returns_soft_max_in_tokens_when_token_counting_is_enabled(self):
        opts = ChunkingOptions(max_tokens=100, new_after_n_tokens=80, tokenizer="cl100k_base")
        assert opts.soft_max == 80

    def it_defaults_soft_max_to_hard_max_for_token_counting(self):
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        assert opts.soft_max == 100

    def it_creates_token_counter_when_tokenizer_is_specified(self):
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        assert opts.token_counter is not None

    def it_returns_no_token_counter_when_tokenizer_is_not_specified(self):
        opts = ChunkingOptions(max_characters=500)
        assert opts.token_counter is None

    def it_measures_text_in_characters_by_default(self):
        opts = ChunkingOptions(max_characters=500)
        text = "Hello, World!"
        assert opts.measure(text) == len(text)


# ================================================================================================
# TOKEN COUNTER
# ================================================================================================


class DescribeTokenCounter:
    """Unit-test suite for `unstructured.chunking.base.TokenCounter` objects."""

    @pytest.fixture
    def _tiktoken_installed(self):
        """Skip test if tiktoken is not installed."""
        pytest.importorskip("tiktoken")

    def it_counts_tokens_using_encoding_name(self, _tiktoken_installed: None):
        counter = TokenCounter("cl100k_base")
        # -- "Hello, World!" is typically tokenized as ["Hello", ",", " World", "!"] = 4 tokens --
        count = counter.count("Hello, World!")
        assert isinstance(count, int)
        assert count > 0

    def it_counts_tokens_using_model_name(self, _tiktoken_installed: None):
        counter = TokenCounter("gpt-4")
        count = counter.count("Hello, World!")
        assert isinstance(count, int)
        assert count > 0

    @pytest.mark.parametrize(
        ("text", "expected_count"),
        [
            ("Hello, World!", 4),
            ("<|endoftext|>", 7),
            ("<|endofprompt|>", 7),
            ("<|fim_prefix|>", 7),
            ("<|fim_middle|>", 7),
            ("<|fim_suffix|>", 7),
        ],
    )
    def it_counts_special_token_spellings_as_ordinary_text(
        self, text: str, expected_count: int, _tiktoken_installed: None
    ):
        assert TokenCounter("cl100k_base").count(text) == expected_count

    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    @pytest.mark.parametrize("max_tokens", [4, 100])
    def it_chunks_literal_special_token_spellings_without_losing_text(
        self, chunker, max_tokens: int, _tiktoken_installed: None
    ):
        import tiktoken

        text = "<|endoftext|><|fim_prefix|>"
        chunks = list(chunker([Text(text)], max_tokens=max_tokens, tokenizer="cl100k_base"))

        assert "".join(chunk.text for chunk in chunks) == text
        encoder = tiktoken.get_encoding("cl100k_base")
        assert all(len(encoder.encode_ordinary(chunk.text)) <= max_tokens for chunk in chunks)
        if max_tokens == 100:
            assert [chunk.text for chunk in chunks] == [text]

    def it_lazily_imports_tiktoken(self, _tiktoken_installed: None):
        counter = TokenCounter("cl100k_base")
        # -- encoder should not be initialized until count is called --
        assert "_encoder" not in counter.__dict__
        counter.count("test")
        # -- now encoder should be cached --
        assert "_encoder" in counter.__dict__

    def it_traverses_the_vocabulary_once_per_encoding(
        self, _tiktoken_installed: None, monkeypatch: pytest.MonkeyPatch
    ):
        """A fresh counter reuses the shared vocabulary bound instead of re-traversing it."""
        import tiktoken

        chunking_base._max_token_bytes_for_encoding.cache_clear()
        original_decode = tiktoken.Encoding.decode_single_token_bytes
        decode_calls = [0]

        def counting_decode_single_token_bytes(self, token: int) -> bytes:
            decode_calls[0] += 1
            return original_decode(self, token)

        monkeypatch.setattr(
            tiktoken.Encoding, "decode_single_token_bytes", counting_decode_single_token_bytes
        )

        first = TokenCounter("gpt2").max_token_bytes
        traversal_calls = decode_calls[0]
        second = TokenCounter("gpt2").max_token_bytes

        assert first > 0
        assert traversal_calls > 0
        assert second == first
        # -- the second counter neither re-traverses nor duplicates the bound -- #
        assert decode_calls[0] == traversal_calls


# ================================================================================================
# TEXT SPLITTER (TOKEN MODE)
# ================================================================================================


class DescribeTextSplitterTokenMode:
    """Unit-test suite for `_TextSplitter` in token-based chunking mode."""

    @pytest.fixture
    def _tiktoken_installed(self):
        """Skip test if tiktoken is not installed."""
        pytest.importorskip("tiktoken")

    def it_makes_progress_when_one_code_point_exceeds_the_token_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        opts = ChunkingOptions(max_tokens=1, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(
            ChunkingOptions,
            "measure",
            lambda _self, text: 0 if not text else (2 if text.startswith("🫠") else len(text)),
        )

        fragment, remainder = _TextSplitter(opts)("🫠a")

        assert fragment == "🫠"
        assert remainder == "a"

    def it_returns_text_unchanged_when_under_token_limit(self, _tiktoken_installed: None):
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        split = _TextSplitter(opts)

        text = "Hello, World!"
        fragment, remainder = split(text)

        assert fragment == text
        assert remainder == ""

    def it_splits_oversized_text_respecting_token_limit(self, _tiktoken_installed: None):
        opts = ChunkingOptions(max_tokens=10, tokenizer="cl100k_base")
        split = _TextSplitter(opts)

        # -- create text that exceeds 10 tokens --
        text = "The quick brown fox jumps over the lazy dog. " * 5
        fragment, remainder = split(text)

        # -- fragment should be non-empty and have fewer tokens than the limit --
        assert len(fragment) > 0
        assert len(remainder) > 0
        assert opts.measure(fragment) <= 10

    def it_prefers_separator_boundaries_when_splitting(self, _tiktoken_installed: None):
        opts = ChunkingOptions(max_tokens=15, tokenizer="cl100k_base")
        split = _TextSplitter(opts)

        # -- text with clear sentence boundaries --
        text = "First sentence here. Second sentence here. Third sentence here."
        fragment, remainder = split(text)

        # -- should split on a sentence/word boundary, not mid-word --
        assert fragment.endswith(".") or fragment[-1].isalnum()
        assert not fragment.endswith(" ")

    def it_handles_text_with_no_good_split_points(self, _tiktoken_installed: None):
        opts = ChunkingOptions(max_tokens=5, tokenizer="cl100k_base")
        split = _TextSplitter(opts)

        # -- single long word repeated --
        text = "Supercalifragilisticexpialidocious " * 10
        fragment, remainder = split(text)

        # -- should still produce a valid split --
        assert len(fragment) > 0
        assert opts.measure(fragment) <= 5

    def it_applies_token_based_overlap_not_character_based(self, _tiktoken_installed: None):
        """Overlap in token mode should be measured in tokens, not characters."""
        # -- 3 tokens of overlap --
        opts = ChunkingOptions(max_tokens=10, tokenizer="cl100k_base", overlap=3)
        split = _TextSplitter(opts)

        # -- text that will need to be split (14 tokens total) --
        text = "apple banana cherry date elderberry fig grape honeydew kiwi lemon"
        fragment, remainder = split(text)

        # -- verify exact fragment content (8 tokens, split at sentence boundary) --
        assert fragment == "apple banana cherry date elderberry fig grape"
        assert opts.measure(fragment) == 8

        # -- verify exact remainder content (overlap + remaining text) --
        # -- "fig grape" is the 3-token overlap from end of fragment --
        assert remainder == "fig grape honeydew kiwi lemon"
        # -- remainder starts with overlap words from fragment --
        assert remainder.startswith("fig grape")

    def it_computes_token_overlap_tail_correctly(self, _tiktoken_installed: None):
        """Test the _get_token_overlap_tail helper method."""
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        splitter = _TextSplitter(opts)

        text = "The quick brown fox jumps over the lazy dog."
        # -- request 3 tokens worth of tail --
        tail = splitter._get_token_overlap_tail(text, 3)

        # -- verify exact tail content: "lazy dog." is exactly 3 tokens --
        assert tail == "lazy dog."
        assert len(enc.encode(tail)) == 3

    def it_handles_overlap_when_text_has_fewer_tokens_than_target(self, _tiktoken_installed: None):
        """When text has fewer tokens than overlap target, return all text."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        splitter = _TextSplitter(opts)

        short_text = "Hello"  # Just 1 token
        tail = splitter._get_token_overlap_tail(short_text, 5)

        # -- should return the entire text (stripped) --
        assert tail == "Hello"

    @pytest.mark.parametrize(
        ("text", "overlap", "expected_tail"),
        [
            # -- a spaced script keeps whole words; an unbroken identifier has no inner start -- #
            ("one two three", 6, "three"),
            ("abcdefghij", 3, ""),
            # -- Chinese: every character is a start, so the tail is the longest that fits -- #
            ("一二三四五六七八九十", 3, "八九十"),
            ("一二三四五六七八九十", 30, "一二三四五六七八九十"),
            # -- Thai: the combining vowel in `กั` is never a start; `ด` is -- #
            ("abกัด", 3, "กัด"),
            ("abกัด", 2, "ด"),
            ("abกัด", 1, "ด"),
            # -- a Myanmar consonant after a virama belongs to the same grapheme -- #
            ("က္က", 1, ""),
            ("က္က", 3, "က္က"),
            # -- do not start at a joiner attached to a preceding character -- #
            ("中\u200d文", 2, "文"),
            # -- a Latin word following a marked unspaced grapheme can start after it -- #
            ("中\u0301hello", 5, "hello"),
            ("中\ufe0fhello", 5, "hello"),
        ],
    )
    def it_starts_a_whole_word_tail_at_any_character_of_an_unspaced_script(
        self, text: str, overlap: int, expected_tail: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Chinese, Japanese and Thai write no spaces; their only word start was the first one."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base", overlap=overlap)
        monkeypatch.setattr(ChunkingOptions, "measure", lambda _self, s: len(s))
        monkeypatch.setattr(TokenCounter, "max_token_bytes", 32)
        split = _TextSplitter(opts)

        tail = split._get_token_overlap_tail(text, overlap, allow_partial_word=False)

        assert tail == expected_tail

    def it_drops_a_prefix_that_alone_would_split_text_that_fits_the_window(
        self, _tiktoken_installed: None
    ):
        """The synthetic prefix is not worth splitting an element that fits on its own."""
        opts = ChunkingOptions(max_tokens=8, tokenizer="cl100k_base", overlap=3)
        split = _TextSplitter(opts)
        prefix, source = "alpha beta gamma", "one two three four five six"
        prefix_len = len(prefix) + len(opts.text_separator)

        assert opts.measure(prefix + opts.text_separator + source) > opts.hard_max

        assert split(prefix + opts.text_separator + source, prefix_len) == (source, "")

    def it_keeps_the_prefix_on_the_first_split_of_text_that_does_not_fit_alone(
        self, _tiktoken_installed: None
    ):
        """Only a prefix that alone causes the split is dropped; an oversized element keeps it."""
        opts = ChunkingOptions(max_tokens=8, tokenizer="cl100k_base", overlap=3)
        split = _TextSplitter(opts)
        prefix, source = "alpha beta gamma", "one two three four five six seven eight nine"
        prefix_len = len(prefix) + len(opts.text_separator)

        fragment, remainder = split(prefix + opts.text_separator + source, prefix_len)

        assert fragment.startswith(prefix)
        assert opts.measure(fragment) <= opts.hard_max
        assert remainder

    def it_produces_correct_overlapping_splits(self, _tiktoken_installed: None):
        """Verify the complete split-with-overlap behavior works correctly."""
        opts = ChunkingOptions(max_tokens=8, tokenizer="cl100k_base", overlap=2)
        split = _TextSplitter(opts)

        # -- create text that will need multiple splits (12 tokens total) --
        text = "one two three four five six seven eight nine ten eleven twelve"

        # -- first split --
        fragment1, remainder1 = split(text)

        # -- verify exact first fragment (8 tokens) --
        assert fragment1 == "one two three four five six seven eight"
        assert opts.measure(fragment1) == 8

        # -- verify exact remainder with overlap --
        # -- "seven eight" is the 2-token overlap from end of fragment1 --
        assert remainder1 == "seven eight nine ten eleven twelve"
        assert remainder1.startswith("seven eight")

        # -- second split consumes remainder completely (6 tokens, under limit) --
        fragment2, remainder2 = split(remainder1)
        assert fragment2 == "seven eight nine ten eleven twelve"
        assert remainder2 == ""

    def it_makes_progress_when_prefix_is_wholly_covered_by_overlap(self, _tiktoken_installed: None):
        """A split prefix wholly covered by overlap must advance instead of looping."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base", overlap=20)
        split = _TextSplitter(opts)

        # Prefix before space is "a" (1 token), which is <= overlap (20 tokens)
        text = "a " + "x" * 10_000
        fragment, remainder = split(text)

        assert fragment
        assert opts.measure(fragment) <= 100
        assert len(remainder) < len(text)
        assert remainder != text

        chunks: list[str] = [fragment]
        while remainder:
            fragment, remainder = split(remainder)
            chunks.append(fragment)

        assert len(chunks) == 16
        assert chunks[0].startswith("a x")
        assert all(set(c).issubset({"a", " ", "x"}) for c in chunks)

    def it_bounds_tokenizer_work_on_a_separator_dense_oversized_text(
        self, _tiktoken_installed: None, monkeypatch: pytest.MonkeyPatch
    ):
        """Splitting separator-dense text does bounded tokenizer work instead of scanning it."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base", overlap=0)
        split = _TextSplitter(opts)
        original_count = chunking_base.TokenCounter.count
        work = [0, 0]

        def counting_count(self: chunking_base.TokenCounter, text: str) -> int:
            work[0] += 1
            work[1] += len(text)
            return original_count(self, text)

        monkeypatch.setattr(chunking_base.TokenCounter, "count", counting_count)

        text = "a " * 5_000
        fragment, remainder = split(text)

        assert fragment
        assert len(remainder) < len(text)
        assert work[0] <= 64
        assert work[1] <= 2 * len(text)

    def it_returns_fitting_text_unchanged_when_a_prefix_overflows(self, _tiktoken_installed: None):
        """A truncated run can take more tokens than the completed one; a fit stays whole."""
        opts = ChunkingOptions(max_tokens=242, tokenizer="gpt2")
        text = "a!" * 120 + "a" + "0" * 16

        fragment, remainder = _TextSplitter(opts)(text)

        assert fragment == text
        assert remainder == ""

    def it_splits_long_tab_indentation_within_the_token_budget(self, _tiktoken_installed: None):
        """Leading code indentation is emitted in budget-sized chunks, not one oversized one."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base")
        split = _TextSplitter(opts)
        text = "\t" * 100_000 + "print(1)"

        fragments: list[str] = []
        remainder = text
        while remainder:
            prior = remainder
            fragment, remainder = split(prior)
            assert fragment
            assert opts.measure(fragment) <= 100
            assert len(remainder) < len(prior)
            fragments.append(fragment)

        assert "".join(fragments) == text
        assert fragments[-1].endswith("print(1)")

    def it_bounds_tokenizer_work_on_long_tab_indentation(
        self, _tiktoken_installed: None, monkeypatch: pytest.MonkeyPatch
    ):
        """The fallback scan must not re-measure every prefix of a long indentation run."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base", overlap=0)
        split = _TextSplitter(opts)
        original_count = chunking_base.TokenCounter.count
        work = [0, 0]

        def counting_count(self: chunking_base.TokenCounter, text: str) -> int:
            work[0] += 1
            work[1] += len(text)
            return original_count(self, text)

        monkeypatch.setattr(chunking_base.TokenCounter, "count", counting_count)

        text = "\t" * 100_000 + "print(1)"
        fragment, remainder = split(text)

        assert fragment
        assert len(remainder) < len(text)
        assert opts.measure(fragment) <= 100
        assert work[0] <= 64
        # -- the old fallback tokenized the whole tab run twice; bounded work stays under one --
        # -- pass over the text (the fitting window probes plus a short fallback scan) -- #
        assert work[1] < len(text)

    def it_bounds_candidate_work_for_short_content_before_long_tabs(
        self, _tiktoken_installed: None, monkeypatch: pytest.MonkeyPatch
    ):
        """Every whitespace run is evaluated once, so long tabs after short content stay cheap."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="cl100k_base", overlap=20)
        split = _TextSplitter(opts)
        original_trimmed_prefix = chunking_base._TextSplitter._trimmed_prefix
        candidate_work = [0, 0]

        def counting_trimmed_prefix(s: str, end: int) -> str:
            candidate_work[0] += 1
            candidate_work[1] += end
            return original_trimmed_prefix(s, end)

        monkeypatch.setattr(
            chunking_base._TextSplitter, "_trimmed_prefix", staticmethod(counting_trimmed_prefix)
        )

        text = "a" + "\t" * 16_384 + "print(1)"
        fragment, remainder = split(text)

        assert fragment == "a"
        # -- the discarded tab run sits on the left of the cut, so the overlap must separate -- #
        # -- the words it would otherwise fuse -- #
        assert remainder == "a print(1)"
        assert opts.measure(fragment) <= 100
        # -- scanning every position in this 16,384-tab run would slice about 134 million -- #
        # -- characters; evaluating the whitespace run as one candidate bounds the work -- #
        assert candidate_work[0] <= 64
        assert candidate_work[1] <= 64 * len(text)

    @pytest.mark.parametrize(
        ("run", "separators"),
        [
            (" ", None),
            ("\n", None),
            (" \n", None),
            ("\t", ("\t",)),
        ],
    )
    def it_bounds_preferred_separator_work_inside_one_whitespace_run(
        self,
        run: str,
        separators: tuple[str, ...] | None,
        _tiktoken_installed: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A separator run covered by overlap is one candidate, not one per character."""
        kwargs = {"max_tokens": 100, "tokenizer": "cl100k_base", "overlap": 20}
        if separators is not None:
            kwargs["text_splitting_separators"] = separators
        opts = ChunkingOptions(**kwargs)
        split = _TextSplitter(opts)
        original_trimmed_prefix = chunking_base._TextSplitter._trimmed_prefix
        candidate_work = [0, 0]

        def counting_trimmed_prefix(s: str, end: int) -> str:
            candidate_work[0] += 1
            candidate_work[1] += end
            return original_trimmed_prefix(s, end)

        monkeypatch.setattr(
            chunking_base._TextSplitter, "_trimmed_prefix", staticmethod(counting_trimmed_prefix)
        )

        text = "a" + run * 16_384 + "print(1)"
        fragment, remainder = split(text)

        assert fragment == "a"
        assert remainder == "a print(1)"
        assert candidate_work[0] <= 64
        assert candidate_work[1] <= 64 * len(text)

    def it_does_not_insert_a_space_into_an_unbroken_word(self, _tiktoken_installed: None):
        """Overlap keeps concatenation direct when the cut had no whitespace on either side."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="gpt2", overlap=20)
        text = "a!" * 200

        fragment, remainder = _TextSplitter(opts)(text)

        assert fragment
        assert " " not in fragment
        assert " " not in remainder
        assert fragment in text
        assert remainder in text

    @pytest.mark.parametrize("text", ["a!" * 128 + "\ud800", "a!" * 128 + "\ud83d\ude00"])
    def it_splits_text_with_surrogate_code_units(self, text: str, _tiktoken_installed: None):
        """The conservative bound accepts the text the tokenizer's counter accepts."""
        opts = ChunkingOptions(max_tokens=100, tokenizer="gpt2")
        split = _TextSplitter(opts)

        fragments: list[str] = []
        remainder = text
        while remainder:
            prior = remainder
            fragment, remainder = split(prior)
            assert fragment
            assert opts.measure(fragment) <= 100
            assert len(remainder) < len(prior)
            fragments.append(fragment)

        assert "".join(fragments) == text


# ================================================================================================
# PUBLIC TOKEN CHUNKING
# ================================================================================================


class DescribePublicTokenChunking:
    """Regression suite for public basic and by-title chunkers in token mode."""

    @pytest.fixture
    def _tiktoken_installed(self):
        """Skip test if tiktoken is not installed."""
        pytest.importorskip("tiktoken")

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_keeps_the_first_word_when_token_overlap_already_starts_at_a_word_boundary(
        self, chunker, _tiktoken_installed: None
    ):
        # -- "200 OK" fits in two tokens but the space before "200" costs another. --
        chunks = chunker(
            [Text("HTTP 200 OK means success")], max_tokens=4, tokenizer="cl100k_base", overlap=2
        )

        assert [chunk.text for chunk in chunks] == ["HTTP 200 OK", "200 OK means success"]

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_chunks_long_tab_indentation_within_the_token_budget(
        self, chunker, _tiktoken_installed: None
    ):
        import tiktoken

        text = "\t" * 100_000 + "print(1)"
        chunks = list(chunker([CodeSnippet(text)], max_tokens=100, tokenizer="cl100k_base"))

        encoder = tiktoken.get_encoding("cl100k_base")
        assert len(chunks) > 1
        assert all(len(encoder.encode_ordinary(chunk.text)) <= 100 for chunk in chunks)
        assert "".join(chunk.text for chunk in chunks) == text

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_keeps_a_fitting_text_whole_when_a_prefix_overflows(
        self, chunker, _tiktoken_installed: None
    ):
        text = "a!" * 120 + "a" + "0" * 16
        chunks = list(chunker([Text(text)], max_tokens=242, tokenizer="gpt2"))

        assert [chunk.text for chunk in chunks] == [text]

    @pytest.mark.parametrize("run", [" ", "\n", " \n", "\t"])
    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_keeps_short_content_before_long_whitespace_with_overlap(
        self, chunker, run: str, _tiktoken_installed: None
    ):
        import tiktoken

        text = "a" + run * 16_384 + "print(1)"
        chunks = list(
            chunker([CodeSnippet(text)], max_tokens=100, tokenizer="cl100k_base", overlap=20)
        )

        encoder = tiktoken.get_encoding("cl100k_base")
        assert len(chunks) > 1
        assert all(len(encoder.encode_ordinary(chunk.text)) <= 100 for chunk in chunks)
        # -- the payload survives: the short content leads and the following code is not -- #
        # -- lost to the whitespace run (the overlap tail re-prefixes "a" to the code) -- #
        assert chunks[0].text == "a"
        assert chunks[-1].text == "a print(1)"
        # -- the discarded whitespace is gone, but the words on either side do not fuse -- #
        assert "aprint" not in "".join(chunk.text for chunk in chunks)

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_chunks_a_text_with_a_lone_surrogate(self, chunker, _tiktoken_installed: None):
        import tiktoken

        text = "a!" * 128 + "\ud800"
        chunks = list(chunker([Text(text)], max_tokens=100, tokenizer="gpt2"))

        encoder = tiktoken.get_encoding("gpt2")
        assert "".join(chunk.text for chunk in chunks) == text
        assert all(len(encoder.encode_ordinary(chunk.text)) <= 100 for chunk in chunks)

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_keeps_a_fitting_text_with_a_lone_surrogate_whole(
        self, chunker, _tiktoken_installed: None
    ):
        text = "a!" * 10 + "\ud800"
        chunks = list(chunker([Text(text)], max_tokens=100, tokenizer="gpt2"))

        assert [chunk.text for chunk in chunks] == [text]


class DescribeInterChunkOverlapInTokenMode:
    """Regression suite for `overlap_all=True` between whole chunks under token-based chunking."""

    @pytest.fixture
    def _tiktoken_installed(self):
        """Skip test if tiktoken is not installed."""
        pytest.importorskip("tiktoken")

    # -- 140 tokens with cl100k_base --
    SECTION_ONE = (
        "The Stanley Cup is the championship trophy awarded annually to the National "
        "Hockey League playoff champion. It was donated in 1892 by Lord Stanley of "
        "Preston, then Governor General of Canada, and is the oldest trophy competed "
        "for by professional athletes in North America. Unlike the trophies of the "
        "other major professional sports leagues, a new Stanley Cup is not made each "
        "year; the champions keep the cup until a new champion is crowned. The cup is "
        "made of silver and nickel alloy, stands just under ninety centimetres tall "
        "and weighs about fifteen and a half kilograms, and every winning player, "
        "coach and member of the management staff gets a day with the cup, a tradition "
        "that has produced stories from around the world."
    )
    # -- 115 tokens with cl100k_base --
    SECTION_TWO = (
        "The original bowl was purchased by Lord Stanley from a London silversmith for "
        "ten guineas, which was roughly fifty dollars at the time, and was first "
        "awarded in 1893 to the Montreal Amateur Athletic Association. The cup grew "
        "taller over the decades as rings and bands were added to hold the names of "
        "winning teams and players, and when the body was redesigned in 1947 the older "
        "bands were retired to the Hockey Hall of Fame so the trophy could stay a "
        "stable size. A replica was built in 1963 and is the one that travels with "
        "players today."
    )

    @staticmethod
    def _tail_carried_before(chunk_text: str, following: str) -> str:
        """Overlap text a chunk carries in front of `following`."""
        assert chunk_text.endswith(following)
        return chunk_text[: -len(following)].rstrip("\n")

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_carries_the_requested_number_of_tokens_into_the_next_chunk(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """The issue reproduction carries the requested token count at a word boundary."""
        import tiktoken

        first, second = self.SECTION_ONE, self.SECTION_TWO

        chunks = list(
            chunker(
                [Text(first), Text(second)],
                max_tokens=200,
                tokenizer="cl100k_base",
                overlap=20,
                overlap_all=True,
            )
        )

        encode = tiktoken.get_encoding("cl100k_base").encode_ordinary
        assert len(chunks) == 2
        assert chunks[0].text == first
        assert all(len(encode(chunk.text)) <= 200 for chunk in chunks)
        tail = self._tail_carried_before(chunks[1].text, second)
        assert len(encode(tail)) == 20
        assert first.endswith(" " + tail)

    @staticmethod
    def _chunk_texts(
        chunker: Callable[..., Iterable[Element]],
        elements: list[Element],
        max_tokens: int,
        overlap: int,
    ) -> list[str]:
        """Chunk through a public API with mixed narrative/table pre-chunks enabled."""
        return [
            chunk.text
            for chunk in chunker(
                elements,
                max_tokens=max_tokens,
                tokenizer="cl100k_base",
                overlap=overlap,
                overlap_all=True,
                isolate_table=False,
            )
        ]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_omits_an_inter_chunk_tail_that_cannot_start_on_a_word_boundary(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A final word too long for the overlap is not sliced into a synthetic partial word."""
        first = "red green antidisestablishmentarianism"
        second = "one two three four five"

        texts = self._chunk_texts(chunker, [Text(first), Text(second)], 9, 2)

        assert texts == [first, second]

    @pytest.mark.parametrize(
        ("first", "overlap", "expected_tail"),
        [
            (Text("one one hello"), 1, "hello"),
            (Text("one three b"), 2, "three b"),
            # -- A word can cost more on its own than the whole phrase ending with it. --
            (Text("a bureaucracy"), 3, "a bureaucracy"),
            (Text("a bureaucracy a"), 3, "a bureaucracy a"),
            (Text("one two three a wonderful"), 2, "a wonderful"),
            (Text("a bureaucracy bureaucracy"), 3, "a bureaucracy bureaucracy"),
            (Text("one bureaucracy a"), 2, "a"),
            (Text("one two three a bureaucracy"), 1, ""),
            (Text("one one \U0001f44d"), 2, ""),
            (CodeSnippet("a b c          "), 2, "b c"),
            # -- Both snippets cost two tokens before stripping, but three and five after. --
            (CodeSnippet(" wonderful "), 3, "wonderful"),
            (CodeSnippet(" bureaucracy "), 3, ""),
        ],
    )
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_measures_the_word_aligned_tail_it_actually_emits(
        self,
        chunker: Callable[..., Iterable[Element]],
        first: Element,
        overlap: int,
        expected_tail: str,
        _tiktoken_installed: None,
    ):
        """Measure at word starts without charging for whitespace that will be stripped."""
        following = "four five six"
        chunks = list(
            chunker(
                [first, Text(following)],
                max_tokens=12,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=overlap,
                overlap_all=True,
            )
        )

        assert len(chunks) == 2
        assert chunks[0].text == first.text
        assert self._tail_carried_before(chunks[1].text, following) == expected_tail

    # -- Han and Thai paragraphs with no whitespace inside (150 to 280 tokens with cl100k_base) -- #
    HAN_PARAGRAPH = (
        "人工智能正在改变软件工程的每一个环节从需求分析到代码生成再到测试与运维机器学习模型可以帮助工程师"
        "更快地理解大型代码库自动生成单元测试并预测潜在缺陷然而这些工具也带来了新的挑战例如模型幻觉数据隐私"
        "以及对生成代码质量的信任问题工程师需要建立新的审查流程以确保自动化产出符合安全标准和业务预期"
    )
    HAN_PARAGRAPH_TWO = (
        "在分布式系统中一致性哈希被广泛用于减少节点增减时的数据迁移代价相比传统的取模哈希一致性哈希将键空间"
        "和节点映射到同一个环上每个键顺时针找到第一个节点作为归属当节点加入或离开时只有相邻区间的数据需要"
        "重新分配从而显著降低了迁移量不过虚拟节点的引入使得环的维护更加复杂需要在性能与均衡之间做出权衡"
    )
    THAI_PARAGRAPH = (
        "ภาษาไทยไม่มีการเว้นวรรคระหว่างคำดังนั้นการหาตำแหน่งเริ่มต้นของคำจึงต้องอาศัยตัวอักษรแทนการค้นหาช่องว่าง"
        "เครื่องมือที่แบ่งข้อความเป็นก้อยสามารถทำซ้ำส่วนท้ายของก้อยก่อนหน้าได้ในปริมาณเท่ากับจำนวนโทเคน"
        "ที่ผู้ใช้กำหนดแม้ในข้อความที่ไม่มีช่องว่างเลยก็ตาม"
    )
    THAI_PARAGRAPH_TWO = (
        "การคำนวณเชิงควอนตัมใช้ปรากฏการณ์ซ้อนทับและพัวพันเพื่อทำการคำนวณบางประเภทให้เร็วขึ้นอย่างมีนัยสำคัญ"
        "แต่คอมพิวเตอร์เชิงควอนตัมในปัจจุบันยังมีข้อจำกัดด้านการสลายตัวของสถานะควอนตัมและความคลาดเคลื่อน"
        "ของการประตูเชิงควอนตัมซึ่งทำให้ต้นทุนของการแก้ไขข้อผิดพลาดสูงมากและยังห่างไกลจากการใช้งานจริง"
        "อย่างแพร่หลาย"
    )
    # -- words that are one token each with cl100k_base -- #
    ONE_TOKEN_WORDS = [
        "time",
        "person",
        "year",
        "way",
        "day",
        "thing",
        "man",
        "world",
        "life",
        "hand",
        "part",
        "child",
        "eye",
        "woman",
        "place",
        "work",
        "week",
        "case",
        "point",
        "government",
        "company",
        "number",
        "group",
        "problem",
        "fact",
    ]

    @classmethod
    def _text_of_tokens(cls, n: int) -> str:
        """A whitespace-delimited text of exactly `n` tokens with cl100k_base."""
        import tiktoken

        encode = tiktoken.get_encoding("cl100k_base").encode_ordinary
        words: list[str] = []
        while len(encode(" ".join(words))) < n:
            words.append(cls.ONE_TOKEN_WORDS[len(words) % len(cls.ONE_TOKEN_WORDS)])
        return " ".join(words)

    @pytest.mark.parametrize(
        ("first", "second", "max_tokens"),
        [
            (HAN_PARAGRAPH, HAN_PARAGRAPH_TWO, 300),
            (THAI_PARAGRAPH, THAI_PARAGRAPH_TWO, 400),
        ],
        ids=["han", "thai"],
    )
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_carries_a_token_overlap_into_text_written_without_spaces(
        self,
        chunker: Callable[..., Iterable[Element]],
        first: str,
        second: str,
        max_tokens: int,
        _tiktoken_installed: None,
    ):
        """Chinese and Thai have no word start after whitespace; their overlap was always empty."""
        import tiktoken

        encode = tiktoken.get_encoding("cl100k_base").encode_ordinary
        chunks = list(
            chunker(
                [Text(first), Text(second)],
                max_tokens=max_tokens,
                tokenizer="cl100k_base",
                overlap=50,
                overlap_all=True,
            )
        )

        assert len(chunks) == 2
        assert chunks[0].text == first
        tail = self._tail_carried_before(chunks[1].text, second)
        # -- the tail is the end of the first chunk, about the requested overlap, and starts -- #
        # -- on a character, never on a combining vowel or tone mark -- #
        assert first.endswith(tail)
        assert 0 < len(encode(tail)) <= 50
        assert not unicodedata.category(tail[0]).startswith("M")
        assert len(encode(chunks[1].text)) <= max_tokens

    @pytest.mark.parametrize("first", ["中\u0301hello", "中\ufe0fhello"])
    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    def it_carries_the_word_after_a_marked_unspaced_grapheme(
        self, chunker: Callable[..., Iterable[Element]], first: str, _tiktoken_installed: None
    ):
        """A combining mark must not hide the boundary before the following Latin word."""
        chunks = list(
            chunker(
                [Text(first), Text("omega")],
                max_tokens=20,
                new_after_n_tokens=0,
                tokenizer="cl100k_base",
                overlap=1,
                overlap_all=True,
            )
        )
        assert [chunk.text for chunk in chunks] == [first, "hello\n\nomega"]

    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    def it_does_not_start_overlap_inside_a_myanmar_grapheme(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A consonant following a virama cannot be detached from its grapheme."""
        chunks = list(
            chunker(
                [Text("က္က"), Text("hello world")],
                max_tokens=20,
                new_after_n_tokens=0,
                tokenizer="cl100k_base",
                overlap=2,
                overlap_all=True,
            )
        )
        assert [chunk.text for chunk in chunks] == ["က္က", "hello world"]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_still_omits_the_overlap_after_an_unbroken_latin_identifier(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A long URL has no inner start in a spaced script; it still hands on nothing."""
        url = "https://example.com/" + "a" * 120

        chunks = list(
            chunker(
                [Text(url), Text("omega")],
                max_tokens=60,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=8,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == [url, "omega"]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_keeps_an_element_whole_when_only_the_overlap_prefix_would_split_it(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A prefix of `overlap` tokens no longer splits an element that fits the window alone."""
        elements = [Text(self._text_of_tokens(150)), Text(self._text_of_tokens(190))]

        chunks = list(
            chunker(
                elements,
                max_tokens=200,
                tokenizer="cl100k_base",
                overlap=20,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == [element.text for element in elements]
        assert [chunk.metadata.is_continuation for chunk in chunks] == [None, None]
        assert [chunk.metadata.orig_elements for chunk in chunks] == [[elements[0]], [elements[1]]]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_still_prefixes_the_split_of_an_element_that_does_not_fit_the_window_alone(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Only the prefix that alone causes a split is dropped; an oversized element keeps it."""
        first, second = self._text_of_tokens(150), self._text_of_tokens(230)

        chunks = list(
            chunker(
                [Text(first), Text(second)],
                max_tokens=200,
                tokenizer="cl100k_base",
                overlap=20,
                overlap_all=True,
            )
        )

        assert len(chunks) == 3
        assert chunks[0].text == first
        tail, separator, rest = chunks[1].text.partition("\n\n")
        assert separator
        assert first.endswith(tail)
        assert tail
        assert second.startswith(rest)
        assert [chunk.metadata.is_continuation for chunk in chunks] == [None, None, True]

    @pytest.mark.parametrize("following", [Text("a new word"), Table("a new word")])
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_does_not_emit_a_chunk_containing_only_inter_chunk_overlap(
        self,
        chunker: Callable[..., Iterable[Element]],
        following: Element,
        _tiktoken_installed: None,
    ):
        """A tight narrative or text-only-table split retries without its synthetic prefix."""
        texts = self._chunk_texts(chunker, [Text("a b"), following], 3, 2)

        assert texts == ["a b", "a new word"]

    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    @pytest.mark.parametrize("isolate_table", [True, False])
    def it_preserves_unused_overlap_across_empty_tables_unless_isolated(
        self,
        chunker: Callable[..., Iterable[Element]],
        isolate_table: bool,
        _tiktoken_installed: None,
    ):
        """A table that emits nothing consumes no prefix unless isolation clears it."""
        chunks = chunker(
            [Text("a b"), Table(""), Table("  \n "), Text("omega")],
            max_tokens=12,
            new_after_n_tokens=1,
            tokenizer="cl100k_base",
            overlap=2,
            overlap_all=True,
            isolate_table=isolate_table,
        )
        assert [c.text for c in chunks] == ["a b", "omega" if isolate_table else "a b\n\nomega"]

    @pytest.mark.parametrize("without_text", [Image(None), Text("  \n  ")])
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_does_not_emit_an_overlap_only_chunk_for_an_element_without_text(
        self,
        chunker: Callable[..., Iterable[Element]],
        without_text: Element,
        _tiktoken_installed: None,
    ):
        """An incoming token overlap does not give an empty-text element a chunk of its own."""
        chunks = list(
            chunker(
                [Text("a b"), without_text, Text("omega")],
                max_tokens=12,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=2,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == ["a b", "a b\n\nomega"]

        # -- Multiple empty pre-chunks must neither multiply nor lose the original tail. --
        chunks = chunker(
            [Text("a b"), without_text, PageBreak(""), Text("omega")],
            max_tokens=12,
            new_after_n_tokens=1,
            tokenizer="cl100k_base",
            overlap=2,
            overlap_all=True,
        )
        assert [chunk.text for chunk in chunks] == ["a b", "a b\n\nomega"]

        # -- HTML text cannot supply a tail when the table emits no chunks. This covers a table
        # -- having no text of its own and one whose HTML has no rows for the splitter to emit.
        rows_html = (
            "<table>"
            + "".join(f"<tr><td>visible{index:02d}</td></tr>" for index in range(30))
            + "</table>"
        )
        caption_html = (
            "<table><caption>"
            + " ".join(f"caption{index:02d}" for index in range(30))
            + "</caption></table>"
        )
        source = " ".join(f"source{index:02d}" for index in range(30))
        tables = (
            (Table("", metadata=ElementMetadata(text_as_html=rows_html)), "visible"),
            (Table("  \n  ", metadata=ElementMetadata(text_as_html=rows_html)), "visible"),
            (Table("own text", metadata=ElementMetadata(text_as_html=caption_html)), "caption"),
        )
        for table, html_word in tables:
            chunks = list(
                chunker(
                    [table, Text(source)],
                    max_tokens=16,
                    tokenizer="cl100k_base",
                    overlap=2,
                    overlap_all=True,
                    isolate_table=False,
                )
            )

            assert all(html_word not in chunk.text for chunk in chunks)
            if not any(chunk.text == table.text for chunk in chunks):
                # -- no emitted table text means there is no valid table tail at all --#
                assert chunks[0].text.startswith("source00")

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_retries_without_inter_chunk_overlap_before_splitting_an_oversized_element(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Dropping the incoming prefix does not drop source text or emit an overlap-only split."""
        source = "one two three four five six seven"
        texts = self._chunk_texts(chunker, [Text("a b"), Text(source)], 3, 2)

        assert texts[0] == "a b"
        assert all("a b" not in text for text in texts[1:])
        reconstructed: list[str] = []
        for text in texts[1:]:
            words = text.split()
            overlap = 0
            for size in range(min(len(reconstructed), len(words)), 0, -1):
                if reconstructed[-size:] == words[:size]:
                    overlap = size
                    break
            assert len(words) > overlap
            reconstructed.extend(words[overlap:])
        assert reconstructed == source.split()

    @pytest.mark.parametrize(
        "chunker",
        [
            chunk_elements,
            iter_chunk_elements,
            chunk_by_page,
            iter_chunk_by_page,
            chunk_by_title,
            iter_chunks_by_title,
        ],
    )
    @pytest.mark.parametrize("soft", [0, 1, 2, 4])
    def it_protects_html_rows_when_no_identifier_suffix_fits(
        self, chunker: Callable[..., Iterable[Element]], soft: int, _tiktoken_installed: None
    ) -> None:
        """An omitted prefix must not turn a row-split table into short narrative text."""
        html = "<table>" + "<tr><td>row text</td></tr>" * 20 + "</table>"
        table = Table("short", metadata=ElementMetadata(text_as_html=html))
        chunks = list(
            chunker(
                [Text("antidisestablishmentarianism"), Text("a") if soft else Image(None), table],
                max_tokens=30,
                new_after_n_tokens=soft,
                tokenizer="cl100k_base",
                overlap=1,
                overlap_all=True,
                isolate_table=False,
            )
        )
        assert sum(c.text.count("row text") for c in chunks) == 20
        (restored,) = reconstruct_table_from_chunks(chunks)
        assert restored.metadata.text_as_html == html

    @pytest.mark.parametrize(
        "chunker",
        [
            chunk_elements,
            iter_chunk_elements,
            chunk_by_page,
            iter_chunk_by_page,
            chunk_by_title,
            iter_chunks_by_title,
        ],
    )
    @pytest.mark.parametrize(
        ("table_first", "filetype"), [(False, None), (True, None), (True, FileType.PPTX.mime_type)]
    )
    def it_keeps_row_split_tables_apart_from_narrative(
        self,
        chunker: Callable[..., Iterable[Element]],
        table_first: bool,
        filetype: str | None,
        _tiktoken_installed: None,
    ) -> None:
        """A following Title starts a section without asking the builder whether it fits."""
        html = "<table>" + "<tr><td>row text</td></tr>" * 10 + "</table>"
        metadata = ElementMetadata(text_as_html=html, filetype=filetype)
        table = Table(" ".join(["row text"] * 10), metadata=metadata)
        chunks = list(
            chunker(
                [table, Title("next")] if table_first else [Text("intro"), table],
                max_tokens=60,
                tokenizer="cl100k_base",
                overlap=5,
                overlap_all=True,
                isolate_table=False,
            )
        )
        (restored,) = reconstruct_table_from_chunks(chunks)
        assert restored.text == table.text
        assert restored.metadata.text_as_html == html
        narrative = chunks[-1] if table_first else chunks[0]
        assert isinstance(narrative, CompositeElement)
        assert narrative.text == ("text row text row text\n\nnext" if table_first else "intro")

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    @pytest.mark.parametrize("mode", ["small", "characters", "split_only", "zero", "ppt_fallback"])
    def it_combines_a_table_with_a_title_when_row_protection_is_unneeded(
        self,
        chunker: Callable[..., Iterable[Element]],
        mode: str,
        _tiktoken_installed: None,
    ) -> None:
        rows = 1 if mode == "small" else 10
        html = "<table>" + "<tr><td>row text</td></tr>" * rows + "</table>"
        filetype = FileType.PPT.mime_type if mode == "ppt_fallback" else None
        table = Table("short", metadata=ElementMetadata(text_as_html=html, filetype=filetype))
        sizing: dict[str, Any] = (
            {"max_characters": 60}
            if mode == "characters"
            else {"max_tokens": 60, "tokenizer": "cl100k_base"}
        )
        (chunk,) = chunker(
            [table, Title("next")],
            **sizing,
            overlap=0 if mode == "zero" else 5,
            overlap_all=mode != "split_only",
            isolate_table=False,
        )
        assert isinstance(chunk, CompositeElement)
        assert chunk.text == "short\n\nnext"

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_resets_token_overlap_between_source_documents(
        self,
        chunker: Callable[..., Iterable[Element]],
        _tiktoken_installed: None,
    ) -> None:
        chunks = list(
            chunker(
                [
                    Title("prior", metadata=ElementMetadata(filename="a.txt")),
                    Title("one", metadata=ElementMetadata(filename="b.txt")),
                    Title("two", metadata=ElementMetadata(filename="b.txt")),
                    Title("three", metadata=ElementMetadata(filename="b.txt")),
                    Title("last", metadata=ElementMetadata(filename="c.txt")),
                ],
                max_tokens=20,
                new_after_n_tokens=3,
                overlap=3,
                overlap_all=True,
                tokenizer="cl100k_base",
            )
        )
        assert [c.text for c in chunks] == ["prior", "one\n\ntwo", "one\n\ntwo\n\nthree", "last"]

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    @pytest.mark.parametrize("size", [4, 12])
    def it_tracks_timed_token_prefixes_only_when_retained(
        self, chunker: Callable[..., list[Element]], size: int, _tiktoken_installed: None
    ):
        """Use the intervals of both source elements only if their suffix was emitted."""
        chunks = chunker(
            [
                Text("alpha", metadata=ElementMetadata(segment_start_seconds=1.0)),
                Text("beta", metadata=ElementMetadata(segment_start_seconds=2.0)),
                Text("one two three", metadata=ElementMetadata(segment_start_seconds=3.0)),
            ],
            max_tokens=size,
            new_after_n_tokens=1,
            tokenizer="cl100k_base",
            overlap=3,
            overlap_all=True,
        )
        assert chunks[-1].text == ("alpha\n\nbeta\n\n" if size == 12 else "") + "one two three"
        assert chunks[-1].metadata.segment_start_seconds == (1.0 if size == 12 else 3.0)

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    @pytest.mark.parametrize("size", [4, 12])
    def it_omits_page_coordinates_only_for_a_retained_token_prefix(
        self, chunker: Callable[..., Iterable[Element]], size: int, _tiktoken_installed: None
    ):
        """A dropped prefix leaves the whole source text inside its original page box."""
        box = CoordinatesMetadata(((1, 1), (1, 2), (2, 2), (2, 1)), PixelSpace(10, 10))
        source = Text("one two three", metadata=ElementMetadata(page_number=1, coordinates=box))
        _, last = chunker(
            [CodeSnippet("alpha beta  "), source],
            max_tokens=size,
            new_after_n_tokens=0,
            tokenizer="cl100k_base",
            multipage_sections=False,
            overlap=2,
            overlap_all=True,
        )
        assert last.text == ("alpha beta\n\n" if size == 12 else "") + source.text
        assert last.metadata.coordinates == (None if size == 12 else box)

    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    def it_preserves_html_rows_for_adjacent_tables_after_an_empty_element(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A textless element must not cause adjacent table rows to disappear from chunk text."""

        def table(prefix: str) -> Table:
            rows = "".join(f"<tr><td>{prefix}{i}</td></tr>" for i in range(20))
            return Table("short", metadata=ElementMetadata(text_as_html=f"<table>{rows}</table>"))

        chunks = list(
            chunker(
                [
                    Text("one two three four five six seven eight nine ten"),
                    Image(None),
                    table("first"),
                    table("second"),
                ],
                max_tokens=30,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=4,
                overlap_all=True,
                isolate_table=False,
            )
        )
        text = " ".join(chunk.text for chunk in chunks)
        assert "first19" in text
        assert "second19" in text
        assert len(reconstruct_table_from_chunks(chunks)) == 2

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    @pytest.mark.parametrize(("overlap", "overlap_all"), [(8, True), (0, True), (8, False)])
    def it_sizes_the_tail_after_combining_sections(
        self,
        chunker: Callable[..., Iterable[Element]],
        overlap: int,
        overlap_all: bool,
        _tiktoken_installed: None,
    ):
        """An outgoing tail can include text from both sections of a combined chunk."""
        combined = "alpha beta gamma delta epsilon\n\nzeta"
        following = "one two three four five six seven"
        chunks = list(
            chunker(
                [Title("alpha beta gamma delta epsilon"), Title("zeta"), Title(following)],
                max_tokens=16,
                combine_text_under_n_chars=7,
                tokenizer="cl100k_base",
                overlap=overlap,
                overlap_all=overlap_all,
            )
        )

        expected = f"{combined}\n\n{following}" if overlap and overlap_all else following
        assert [chunk.text for chunk in chunks] == [combined, expected]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_keeps_the_prefix_a_group_was_sized_against_when_the_combined_tail_would_split_it(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A group of whole elements is not split by a longer prefix substituted after grouping.

        The tail of the combined chunk is 4 tokens where the 1-token tail the group was built
        against would make it exactly fill the window.
        """
        elements = [
            Title("one two three four five six", metadata=ElementMetadata(page_number=1)),
            Title("x", metadata=ElementMetadata(page_number=1)),
            Title("next", metadata=ElementMetadata(page_number=1)),
            Text("a b c d e f", metadata=ElementMetadata(page_number=2)),
        ]
        chunks = list(
            chunker(
                elements,
                max_tokens=10,
                combine_text_under_n_chars=8,
                tokenizer="cl100k_base",
                overlap=4,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == [
            "one two three four five six\n\nx",
            "x\n\nnext\n\na b c d e f",
        ]
        assert [type(chunk) for chunk in chunks] == [CompositeElement, CompositeElement]
        assert [[el.text for el in c.metadata.orig_elements] for c in chunks] == [
            ["one two three four five six", "x"],
            ["next", "a b c d e f"],
        ]
        # -- the page of the group is that of its first element, not of a later one --
        assert [c.metadata.page_number for c in chunks] == [1, 1]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_breaks_before_an_element_that_would_overflow_even_with_the_original_prefix(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Stripping a leading space can make the group too large with either prefix."""
        elements = [
            Title("one two three four five six"),
            Title("x"),
            Title("next", metadata=ElementMetadata(page_number=1)),
            Text(" wonderful a b c d e", metadata=ElementMetadata(page_number=2)),
        ]
        chunks = list(
            chunker(
                elements,
                max_tokens=10,
                combine_text_under_n_chars=8,
                tokenizer="cl100k_base",
                overlap=4,
                overlap_all=True,
            )
        )

        assert [c.text for c in chunks] == [
            "one two three four five six\n\nx",
            "five six\n\nx\n\nnext",
            "next\n\nwonderful a b c d e",
        ]
        assert [c.metadata.orig_elements for c in chunks] == [
            elements[:2],
            elements[2:3],
            elements[3:],
        ]
        assert [c.metadata.page_number for c in chunks[1:]] == [1, 2]
        assert not any(c.metadata.is_continuation for c in chunks)

    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    @pytest.mark.parametrize("element_type", [Text, CodeSnippet])
    def it_sizes_a_prefixed_group_using_the_whitespace_it_emits(
        self,
        chunker: Callable[..., Iterable[Element]],
        element_type: type[Text],
        _tiktoken_installed: None,
    ):
        """' wonderful' is one token; 'wonderful' is three. Code retains the leading space."""
        first = "one two three four five six seven eight nine ten"
        elements = [
            Text(first),
            Title("next", metadata=ElementMetadata(page_number=1)),
            element_type(" wonderful a b", metadata=ElementMetadata(page_number=2)),
        ]
        chunks = list(
            chunker(elements, max_tokens=10, tokenizer="cl100k_base", overlap=4, overlap_all=True)
        )

        if element_type is CodeSnippet:
            assert [c.text for c in chunks] == [
                first,
                "seven eight nine ten\n\nnext\n\n wonderful a b",
            ]
            assert chunks[1].metadata.orig_elements == elements[1:]
        else:
            assert [c.text for c in chunks] == [
                first,
                "seven eight nine ten\n\nnext",
                "next\n\nwonderful a b",
            ]
            assert [c.metadata.orig_elements for c in chunks] == [[e] for e in elements]
            assert [c.metadata.page_number for c in chunks[1:]] == [1, 2]
        assert not any(c.metadata.is_continuation for c in chunks)

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_leaves_the_prefix_of_a_group_unchanged_in_character_mode(
        self, chunker: Callable[..., Iterable[Element]]
    ):
        """In character mode the combined chunk's tail is the prefix the group was sized against.

        The predecessor is shorter than `overlap`, so the combined chunk has more text to draw a
        tail from, but the group exactly fills the window and is not split.
        """
        chunks = list(
            chunker(
                [Title("ab"), Title("cde"), Title("next"), Text("fghi jklmn op")],
                max_characters=24,
                combine_text_under_n_chars=7,
                overlap=4,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == ["ab\n\ncde", "cde\n\nnext\n\nfghi jklmn op"]
        assert [[el.text for el in c.metadata.orig_elements] for c in chunks] == [
            ["ab", "cde"],
            ["next", "fghi jklmn op"],
        ]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_does_not_carry_html_from_a_table_combined_as_narrative(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """After combination it is the emitted table text, not the standalone HTML, that matters."""
        title = "alpha beta gamma delta epsilon zeta"
        following = "one two three four five six seven eight nine ten eleven"
        html = "<table><tr><td>hidden</td></tr></table>"
        # -- under `multipage_sections=False`, main's #4978 keeps the table (page 2) from combining
        # -- with a section on another page; the default combines across pages, as this case needs
        chunks = list(
            chunker(
                [
                    Title(title, metadata=ElementMetadata(page_number=1)),
                    Table("short", metadata=ElementMetadata(page_number=2, text_as_html=html)),
                    Title(following, metadata=ElementMetadata(page_number=3)),
                ],
                max_tokens=16,
                tokenizer="cl100k_base",
                overlap=2,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(chunk) for chunk in chunks] == [CompositeElement, CompositeElement]
        assert [chunk.text for chunk in chunks] == [f"{title}\n\nshort", f"short\n\n{following}"]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    @pytest.mark.parametrize(("window", "prefix"), [(5, "a &\n"), (4, "")])
    def it_sizes_a_rebased_table_prefix_with_the_table_separator(
        self,
        chunker: Callable[..., Iterable[Element]],
        window: int,
        prefix: str,
        _tiktoken_installed: None,
    ):
        """The table with its prefix costs five tokens, not six as with a blank line."""
        tables = [Table("a &"), Table("one two three")]
        chunks = list(
            chunker(
                tables,
                max_tokens=window,
                new_after_n_tokens=0,
                tokenizer="cl100k_base",
                overlap=2,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(c) for c in chunks] == [Table, Table]
        assert [c.text for c in chunks] == [tables[0].text, prefix + tables[1].text]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    @pytest.mark.parametrize(
        ("text", "prefix"),
        [
            ("one two three four five", "five six\n\nx\n"),
            ("one   two three four five", "x\n"),
            ("one   two   three   four   five", ""),
        ],
    )
    def it_chooses_between_table_prefixes_with_interior_whitespace_intact(
        self,
        chunker: Callable[..., Iterable[Element]],
        text: str,
        prefix: str,
        _tiktoken_installed: None,
    ):
        """The combined tail, only the builder's tail, or neither fits the actual table."""
        elements = [
            Title("one two three four five six", metadata=ElementMetadata(page_number=1)),
            Title("x", metadata=ElementMetadata(page_number=1)),
            Table(text, metadata=ElementMetadata(page_number=2)),
        ]
        chunks = list(
            chunker(
                elements,
                max_tokens=10,
                combine_text_under_n_chars=8,
                multipage_sections=False,
                tokenizer="cl100k_base",
                overlap=4,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(c) for c in chunks] == [CompositeElement, Table]
        assert [c.text for c in chunks] == ["one two three four five six\n\nx", prefix + text]
        assert chunks[1].metadata.orig_elements == elements[2:]

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_sizes_a_table_combined_with_the_next_section_as_narrative(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """The combined prefix fits after normalization, but not on the standalone table."""
        elements = [
            Title("one two three four five six", metadata=ElementMetadata(page_number=1)),
            Title("x", metadata=ElementMetadata(page_number=1)),
            Table("one   two   three   four   five", metadata=ElementMetadata(page_number=2)),
            # -- on the table's page: under `multipage_sections=False`, #4978 keeps a section on --
            # -- another page from combining with the table --
            Title("z", metadata=ElementMetadata(page_number=2)),
        ]
        chunks = list(
            chunker(
                elements,
                max_tokens=12,
                multipage_sections=False,
                tokenizer="cl100k_base",
                overlap=4,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(c) for c in chunks] == [CompositeElement, CompositeElement]
        assert [c.text for c in chunks] == [
            "one two three four five six\n\nx",
            "five six\n\nx\n\none two three four five\n\nz",
        ]
        assert chunks[1].metadata.orig_elements == elements[2:]

    @pytest.mark.parametrize("chunker", [chunk_elements, iter_chunk_elements])
    def it_measures_the_text_a_whole_table_preserves(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A table's internal whitespace remains part of the emitted token tail."""
        table = Table("first six\n\nlast")
        chunks = list(
            chunker(
                [table, Text("omega")],
                max_tokens=16,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=3,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(chunk) for chunk in chunks] == [Table, CompositeElement]
        assert [chunk.text for chunk in chunks] == [table.text, "six\n\nlast\n\nomega"]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_does_not_size_an_overlap_tail_for_an_isolated_table(
        self,
        chunker: Callable[..., Iterable[Element]],
        _tiktoken_installed: None,
        word_token_counter_: Mock,
    ):
        """The tail of an isolated table is discarded, so it is never measured.

        With token counting, sizing that tail would tokenize a whole table only to throw the
        result away, and `skip_table_chunking=True` lets such a table be arbitrarily large.
        """
        table = Table("cell " * 5_000)  # -- 5,000 tokens to the word counter --
        following = " ".join(f"note{index:02d}" for index in range(60))  # -- 60 tokens --

        chunks = list(
            chunker(
                [table, Text(following)],
                max_tokens=200,
                tokenizer="cl100k_base",
                overlap=8,
                overlap_all=True,
                skip_table_chunking=True,
            )
        )

        assert len(chunks) == 2
        assert isinstance(chunks[0], Table)
        # -- no table tail prefixes the narrative chunk -- #
        assert chunks[1].text == following
        sized = [call.args[1] for call in word_token_counter_.call_args_list]
        assert any(following in text for text in sized)
        assert not any("cell" in text for text in sized)

    @pytest.mark.parametrize("chunker", [chunk_by_title, iter_chunks_by_title])
    def it_does_not_size_a_table_tail_that_by_title_combining_discards(
        self,
        chunker: Callable[..., Iterable[Element]],
        word_overlap_counter_: Mock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A fitting table can combine with the next title on its page.

        Checking compact HTML size is necessary, but computing the discarded table tail is not.
        """

        def unexpected_tail(chunker: _TableChunker) -> str:
            pytest.fail("The combined table should never supply an overlap tail")

        monkeypatch.setattr(_TableChunker, "overlap_text", property(unexpected_tail))
        title = "alpha beta gamma delta epsilon zeta"
        following = "one two three four five six seven eight nine ten eleven"
        html = "<table><tr><td>never emitted visible words</td></tr></table>"

        chunks = list(
            chunker(
                [
                    Title(title, metadata=ElementMetadata(page_number=1)),
                    Table("short", metadata=ElementMetadata(page_number=2, text_as_html=html)),
                    Title(following, metadata=ElementMetadata(page_number=2)),
                ],
                max_tokens=16,
                tokenizer="cl100k_base",
                multipage_sections=False,
                overlap=2,
                overlap_all=True,
                isolate_table=False,
            )
        )

        # -- the table is combined into narrative with the section after it, no chunk carries --
        # -- HTML row text, and that section's prefix is the tail of the chunk before the table --
        assert [type(chunk) for chunk in chunks] == [CompositeElement] * len(chunks)
        assert all("never emitted" not in chunk.text for chunk in chunks)
        assert [chunk.text for chunk in chunks] == [title, f"epsilon zeta\n\nshort\n\n{following}"]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_only_text_the_preceding_chunk_contains(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A tight split drops its incoming prefix, and that dropped text is not carried on."""
        chunks = list(
            chunker(
                [Text("a b c"), Text("!"), Text("omega")],
                max_tokens=4,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=3,
                overlap_all=True,
            )
        )

        # -- "b c" did not fit beside "!" in the second chunk, so the third chunk starts with the --
        # -- second chunk's own text rather than with the overlap that second chunk dropped --
        assert [chunk.text for chunk in chunks] == ["a b c", "!", "!\n\nomega"]

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_no_more_than_its_own_text_when_that_is_shorter_than_the_overlap(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Overlap a chunk only received is not passed on again when its own text is short."""
        chunks = list(
            chunker(
                [Text("alpha beta gamma delta"), Text("!"), Text("omega")],
                max_tokens=40,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=5,
                overlap_all=True,
            )
        )

        assert [chunk.text for chunk in chunks] == [
            "alpha beta gamma delta",
            "alpha beta gamma delta\n\n!",
            "!\n\nomega",
        ]

    NINE_WORDS = "one two three four five six seven eight nine"
    ONE_CELL_TABLE_HTML = f"<table><tr><td>{NINE_WORDS}</td></tr></table>"
    # -- 17 words, 20 tokens with cl100k_base --
    TWENTY_TOKENS = (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho"
    )

    def _chunk_with_prefixed_table(
        self,
        chunker: Callable[..., Iterable[Element]],
        table: Table,
        *following: Element,
    ) -> list[Element]:
        """Chunk a 20-token text, then `table`, in 22-token windows with a 14-token overlap."""
        return list(
            chunker(
                [Text(self.TWENTY_TOKENS), table, *following],
                max_tokens=22,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=14,
                overlap_all=True,
                isolate_table=False,
            )
        )

    @pytest.mark.parametrize("with_html", [False, True])
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_keeps_a_table_that_fits_the_window_whole_when_only_the_prefix_would_split_it(
        self,
        chunker: Callable[..., Iterable[Element]],
        with_html: bool,
        _tiktoken_installed: None,
    ):
        """The synthetic prefix never turns an intact table into `TableChunk` objects."""
        metadata = ElementMetadata(text_as_html=self.ONE_CELL_TABLE_HTML) if with_html else None
        chunks = self._chunk_with_prefixed_table(chunker, Table(self.NINE_WORDS, metadata=metadata))

        # -- prefix (14) + table (9) exceeds the 22-token window; the table alone does not --
        assert [type(chunk) for chunk in chunks] == [CompositeElement, Table]
        assert chunks[1].text == self.NINE_WORDS
        assert chunks[1].metadata.text_as_html == (self.ONE_CELL_TABLE_HTML if with_html else None)

    @pytest.mark.parametrize("with_html", [False, True])
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_a_kept_table_s_own_text_to_the_next_chunk(
        self,
        chunker: Callable[..., Iterable[Element]],
        with_html: bool,
        _tiktoken_installed: None,
    ):
        """The next chunk starts with the table's text, not with the dropped prefix."""
        metadata = ElementMetadata(text_as_html=self.ONE_CELL_TABLE_HTML) if with_html else None
        chunks = self._chunk_with_prefixed_table(
            chunker, Table(self.NINE_WORDS, metadata=metadata), Text("omega")
        )

        assert [type(chunk) for chunk in chunks] == [CompositeElement, Table, CompositeElement]
        assert chunks[2].text == f"{self.NINE_WORDS}\n\nomega"

    # -- a table whose HTML text differs from its `.text` --#
    HIDDEN_TABLE_TEXT = "hidden one two three four five six seven eight nine"
    DIFFERING_TABLE_HTML = (
        "<table>"
        "<tr><td>visible one two three</td></tr>"
        "<tr><td>visible four five six</td></tr>"
        "<tr><td>visible seven eight nine</td></tr>"
        "<tr><td>visible ten eleven twelve</td></tr>"
        "<tr><td>visible thirteen fourteen fifteen</td></tr>"
        "<caption>caption words are not row text</caption>"
        "</table>"
    )

    @pytest.mark.parametrize("oversized", [False, True])
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_the_text_its_chunks_contain_whether_a_table_is_split_from_its_html_or_not(
        self,
        chunker: Callable[..., Iterable[Element]],
        oversized: bool,
        _tiktoken_installed: None,
    ):
        """The tail repeats words of the emitted table chunks, whichever path emitted them."""
        # -- an oversized table is emitted as chunks rebuilt from its HTML; a table that fits is
        # -- emitted with its own text. The tail is drawn from the text each of them contains.
        html = (
            self.DIFFERING_TABLE_HTML
            if oversized
            else "<table><tr><td>visible one two</td></tr></table>"
        )
        table = Table(self.HIDDEN_TABLE_TEXT, metadata=ElementMetadata(text_as_html=html))
        chunks = list(
            chunker(
                [Text("alpha beta gamma"), table, Text("omega")],
                max_tokens=22,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=5,
                overlap_all=True,
                isolate_table=False,
            )
        )

        table_chunks = chunks[1:-1]
        assert table_chunks
        if oversized:
            # -- rebuilt from the HTML: the table's own text is nowhere in the chunks --#
            assert all("visible" in chunk.text for chunk in table_chunks)
            assert all("hidden" not in chunk.text for chunk in table_chunks)
            handed_on = " ".join(
                text
                for row in HtmlTable.from_html_text(html).iter_rows()
                for text in row.iter_cell_texts()
            )
        else:
            # -- fits the window: one `Table` whose text is its own text and whose HTML is not --#
            assert [type(chunk) for chunk in table_chunks] == [Table]
            assert table_chunks[0].text.endswith(self.HIDDEN_TABLE_TEXT)
            assert "visible" in (table_chunks[0].metadata.text_as_html or "")
            handed_on = self.HIDDEN_TABLE_TEXT

        tail = chunks[-1].text[: -len("\n\nomega")]
        assert chunks[-1].text.endswith("\n\nomega")
        # -- the tail is the end of the text the table's chunks contain, and nothing else --#
        assert tail
        assert handed_on.endswith(tail)
        assert all(word in " ".join(chunk.text for chunk in table_chunks) for word in tail.split())

    @pytest.mark.parametrize(
        ("previous_row", "expected_tail"),
        [
            ("nine ten red blue green yellow", "blue green yellow end"),
            ("antidisestablishmentarianism", "end"),
        ],
    )
    @pytest.mark.parametrize(
        "chunker", [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title]
    )
    def it_carries_earlier_table_words_only_when_the_whole_words_fit(
        self,
        chunker: Callable[..., Iterable[Element]],
        previous_row: str,
        expected_tail: str,
        _tiktoken_installed: None,
    ):
        """A short final HTML split leaves space, but the preceding word may not fit."""
        rows = ["one two three four", "five six seven eight", previous_row, "end"]
        html = "<table>" + "".join(f"<tr><td>{row}</td></tr>" for row in rows) + "</table>"
        table = Table(" ".join(rows), metadata=ElementMetadata(text_as_html=html))

        texts = self._chunk_texts(chunker, [table, Text("next")], max_tokens=16, overlap=4)

        assert " ".join(texts[:-1]) == table.text
        assert texts[-2] == "end"
        assert texts[-1] == f"{expected_tail}\n\nnext"

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_a_table_s_own_text_when_its_html_says_the_same_thing(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """A table split from HTML that matches its text still hands on that text."""
        row = "one two three four five six"
        # -- 30 words, more than the 22-token window: the table is split from its HTML --#
        text = " ".join([row] * 5)
        html = "<table>" + f"<tr><td>{row}</td></tr>" * 5 + "</table>"
        table = Table(text, metadata=ElementMetadata(text_as_html=html))
        chunks = list(
            chunker(
                [Text("alpha beta gamma"), table, Text("omega")],
                max_tokens=22,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=5,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert len(chunks) > 3  # -- text, several table chunks, text --#
        assert chunks[-1].text.endswith("\n\nomega")
        tail = chunks[-1].text[: -len("\n\nomega")]
        assert tail
        assert text.endswith(tail)
        emitted = " ".join(chunk.text for chunk in chunks[1:-1]).split()
        assert all(word in emitted for word in tail.split())

    @pytest.mark.parametrize(
        "html",
        [
            "<table><caption>" + " ".join(["beta"] * 200) + "</caption></table>",
            "<table>" + "<tr><td> </td></tr>" * 30 + "</table>",
        ],
    )
    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_hands_on_a_table_s_own_text_when_its_html_has_none_of_it(
        self,
        chunker: Callable[..., Iterable[Element]],
        html: str,
        _tiktoken_installed: None,
    ):
        """A table whose HTML has no cell text is chunked from its own text, and hands that on."""
        # -- every HTML split of this table is blank, so the table is chunked like a text-only one;
        # -- the tail must come from that text, not from the (empty) row text --#
        text = " ".join(["alpha"] * 32)
        table = Table(text, metadata=ElementMetadata(text_as_html=html))
        chunks = list(
            chunker(
                [table, Text("omega zeta")],
                max_tokens=20,
                new_after_n_tokens=1,
                tokenizer="cl100k_base",
                overlap=2,
                overlap_all=True,
                isolate_table=False,
            )
        )

        assert [type(chunk) for chunk in chunks] == [TableChunk, TableChunk, CompositeElement]
        # -- the table's own text is split like a text-only table's: 20 tokens, then the 2-token
        # -- split-boundary overlap and the remaining 12 --#
        assert [chunk.text for chunk in chunks[:-1]] == [
            " ".join(["alpha"] * 20),
            " ".join(["alpha"] * 14),
        ]
        # -- the narrative chunk starts with the 2-token tail of the text the table emitted --#
        assert chunks[-1].text == "alpha alpha\n\nomega zeta"

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_still_splits_a_table_whose_text_is_oversized_on_its_own(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Only a table that fits the window on its own keeps the `Table` type."""
        # -- 24 tokens of text in a 22-token window --
        text = f"{self.NINE_WORDS}{' red blue green' * 5}"
        chunks = self._chunk_with_prefixed_table(chunker, Table(text))

        table_chunks = chunks[1:]
        assert len(table_chunks) > 1
        assert all(isinstance(chunk, TableChunk) for chunk in table_chunks)
        assert all(chunk.metadata.text_as_html is None for chunk in table_chunks)
        # -- the split path is unchanged: no table word is lost --
        assert set(text.split()) <= {word for chunk in table_chunks for word in chunk.text.split()}

    @pytest.mark.parametrize(
        "chunker",
        [chunk_elements, iter_chunk_elements, chunk_by_title, iter_chunks_by_title],
    )
    def it_still_splits_a_table_whose_html_is_oversized_on_its_own(
        self, chunker: Callable[..., Iterable[Element]], _tiktoken_installed: None
    ):
        """Only a table that fits the window on its own keeps the `Table` type."""
        rows = (
            "<table><tr><td>one two three</td></tr>"
            "<tr><td>four five six</td></tr><tr><td>seven eight nine</td></tr></table>"
        )  # -- 40 tokens of HTML in a 22-token window --
        table = Table(self.NINE_WORDS, metadata=ElementMetadata(text_as_html=rows))
        chunks = self._chunk_with_prefixed_table(chunker, table, Text("omega"))

        assert [type(chunk) for chunk in chunks] == [CompositeElement, TableChunk, CompositeElement]
        assert chunks[1].text == self.NINE_WORDS
        assert chunks[1].metadata.text_as_html is not None
        assert chunks[1].metadata.text_as_html.startswith("<table>")
        assert chunks[2].text == f"{self.NINE_WORDS}\n\nomega"


# ================================================================================================
# PRE-CHUNKER
# ================================================================================================


class DescribePreChunker:
    """Unit-test suite for `unstructured.chunking.base.PreChunker` objects."""

    def it_gathers_elements_into_pre_chunks_respecting_the_specified_chunk_size(self):
        elements = [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
            Text("Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua."),
            Title("Ut Enim"),
            Text("Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi."),
            Text("Ut aliquip ex ea commodo consequat."),
            CheckBox(),
        ]

        opts = ChunkingOptions(max_characters=150, new_after_n_chars=65)

        pre_chunk_iter = PreChunker.iter_pre_chunks(elements, opts=opts)

        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Text("Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.")
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Ut Enim"),
            Text("Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi."),
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [Text("Ut aliquip ex ea commodo consequat."), CheckBox()]
        # --
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)


@pytest.fixture
def word_overlap_counter_(word_token_counter_: Mock, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Bound the test words and their separators without loading a tiktoken vocabulary."""
    monkeypatch.setattr(TokenCounter, "max_token_bytes", 32)
    return word_token_counter_


class DescribePreChunkBuilder:
    """Unit-test suite for `unstructured.chunking.base.PreChunkBuilder`."""

    def it_is_empty_on_construction(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=50))

        assert builder._text_length == 0
        assert builder._remaining_space == 50

    def it_accumulates_elements_added_to_it(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=150))

        builder.add_element(Title("Introduction"))
        assert builder._text_length == 12
        assert builder._remaining_space == 136

        builder.add_element(
            Text(
                "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed"
                "lectus porta volutpat.",
            ),
        )
        assert builder._text_length == 112
        assert builder._remaining_space == 36

    def it_will_fit_when_element_has_none_as_text(self):
        builder = PreChunkBuilder(opts=ChunkingOptions())
        assert builder.will_fit(Image(None))

    def it_will_fit_an_oversized_element_when_empty(self):
        builder = PreChunkBuilder(opts=ChunkingOptions())
        assert builder.will_fit(Text("abcd " * 200))

    @pytest.mark.parametrize(
        ("existing_element", "next_element"),
        [
            (Text("abcd"), Text("abcd " * 200)),
            (Table("Heading\nCell text"), Text("abcd " * 200)),
        ],
    )
    def but_not_when_it_already_contains_an_element(
        self, existing_element: Element, next_element: Element
    ):
        builder = PreChunkBuilder(opts=ChunkingOptions())
        builder.add_element(existing_element)

        assert not builder.will_fit(next_element)

    @pytest.mark.parametrize("element", [Text("abcd"), Table("Fruits\nMango")])
    def it_will_not_fit_another_element_when_it_already_contains_a_table(self, element: Element):
        builder = PreChunkBuilder(opts=ChunkingOptions())
        builder.add_element(Table("Heading\nCell text"))

        assert not builder.will_fit(element)

    def it_will_not_fit_a_table_when_the_pre_chunk_already_has_other_elements(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=500))
        builder.add_element(Text("Preamble."))

        assert not builder.will_fit(Table("Heading\nCell text"))

    def it_will_not_fit_an_element_when_it_already_exceeds_the_soft_maxlen(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=100, new_after_n_chars=50))
        builder.add_element(
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit.")  # 55-chars
        )

        assert not builder.will_fit(Text("In rhoncus ipsum."))

    def and_it_will_not_fit_an_element_when_that_would_cause_it_to_exceed_the_hard_maxlen(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=100))
        builder.add_element(
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit.")  # 55-chars
        )

        # -- 55 + 2 (separator) + 44 == 101 --
        assert not builder.will_fit(
            Text("In rhoncus ipsum sed lectus portos volutpat.")  # 44-chars
        )

    def but_it_will_fit_an_element_that_fits(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=100))
        builder.add_element(
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit.")  # 55-chars
        )

        # -- 55 + 2 (separator) + 43 == 100 --
        assert builder.will_fit(Text("In rhoncus ipsum sed lectus porto volutpat."))  # 43-chars

    def it_generates_a_PreChunk_when_flushed_and_resets_itself_to_empty(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=150))
        builder.add_element(Title("Introduction"))
        builder.add_element(
            Text(
                "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed"
                "lectus porta volutpat.",
            ),
        )

        pre_chunk = next(builder.flush())

        # -- pre-chunk builder was reset before the yield, such that the iterator does not need to
        # -- be exhausted before clearing out the old elements and a new pre-chunk can be
        # -- accumulated immediately (first `next()` call is required however, to advance to the
        # -- yield statement).
        assert builder._text_length == 0
        assert builder._remaining_space == 150
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Introduction"),
            Text(
                "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed"
                "lectus porta volutpat.",
            ),
        ]

    def but_it_does_not_generate_a_pre_chunk_on_flush_when_empty(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=150))

        pre_chunks = list(builder.flush())

        assert pre_chunks == []
        assert builder._text_length == 0
        assert builder._remaining_space == 150

    def it_computes_overlap_from_each_pre_chunk_and_applies_it_to_the_next(self):
        opts = ChunkingOptions(overlap=15, overlap_all=True)
        builder = PreChunkBuilder(opts=opts)

        builder.add_element(Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."))
        pre_chunk = list(builder.flush())[0]

        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._text == "Lorem ipsum dolor sit amet consectetur adipiscing elit."

        builder.add_element(Table("In rhoncus ipsum sed lectus porta volutpat."))
        pre_chunk = list(builder.flush())[0]

        assert isinstance(pre_chunk, PreChunk)
        # -- table pre-chunks do not inherit overlap from prior narrative text --
        assert pre_chunk._text == "In rhoncus ipsum sed lectus porta volutpat."

        builder.add_element(Text("Donec semper facilisis metus finibus."))
        pre_chunk = list(builder.flush())[0]

        assert isinstance(pre_chunk, PreChunk)
        # -- narrative after a table does not inherit the table's overlap tail --
        assert pre_chunk._text == "Donec semper facilisis metus finibus."

    @pytest.mark.parametrize(
        ("opts_type", "source_type", "combine_under", "expected_prefix", "expected_reserve"),
        [
            (ChunkingOptions, Table, None, "one", 0),
            (_ByTitleChunkingOptions, Table, None, "", 4),
            (_ByTitleChunkingOptions, Table, 0, "", 4),
            (_ByTitleChunkingOptions, Text, None, "one", 0),
        ],
    )
    def it_reserves_a_table_s_overlap_instead_of_sizing_it_where_combining_discards_it(
        self,
        opts_type: type[ChunkingOptions],
        source_type: type[Element],
        combine_under: int | None,
        expected_prefix: str,
        expected_reserve: int,
        word_overlap_counter_: Mock,
    ):
        """Under token counting, by-title chunking never sizes the tail of a table on its own.

        Basic chunking hands the tail from one pre-chunk to the next itself, so it sizes the
        table's tail. By-title chunking prefixes the next section from the chunk the table was
        combined into, so the tail the builder would size is discarded, and sizing it can mean
        parsing the table's HTML. The builder holds `overlap` tokens free for it instead. A
        pre-chunk of text keeps its tail: it is cheap, and it is exact where a reserve would not
        be. An isolated table hands on nothing in either strategy, as before. The combiner
        replaces the prefix with `combine_text_under_n_chars=0` too, when it combines nothing.
        """
        combine_kwargs = (
            {} if combine_under is None else {"combine_text_under_n_chars": combine_under}
        )
        opts = opts_type(
            max_tokens=10,
            tokenizer="cl100k_base",
            overlap=4,
            overlap_all=True,
            isolate_table=False,
            **combine_kwargs,
        )
        builder = PreChunkBuilder(opts=opts)

        # -- a pre-chunk shorter than `overlap` hands on all of its text, one token here -- #
        builder.add_element(source_type("one"))
        (pre_chunk,) = list(builder.flush())

        assert builder._overlap_prefix == expected_prefix
        assert builder._overlap_reserve == expected_reserve
        # -- the pre-chunk that was flushed is unaffected -- #
        assert pre_chunk._overlap_prefix == ""

        for element in (PageBreak(""), Table(" ")):
            builder.add_element(element)
            (empty,) = list(builder.flush())
            assert not list(empty.iter_chunks())
            assert builder._overlap_prefix == expected_prefix
            assert builder._overlap_reserve == expected_reserve

        builder.add_element(Text("seven eight nine"))
        # -- three words and a five-word element make eight tokens. The one-token prefix that -- #
        # -- was sized leaves room for them in a ten-token window; four reserved tokens do not. -- #
        five_words = Text("ten eleven twelve thirteen fourteen")
        assert builder.will_fit(five_words) is (expected_reserve == 0)

    @pytest.mark.parametrize(
        ("overlap", "overlap_all", "expected"),
        [(2, True, False), (0, True, True), (2, False, True)],
    )
    def it_only_separates_adjacent_tables_under_token_overlap(
        self, overlap: int, overlap_all: bool, expected: bool, word_overlap_counter_: Mock
    ):
        """Keep the existing admission behavior when inter-chunk overlap is disabled."""
        opts = ChunkingOptions(
            max_tokens=20,
            tokenizer="cl100k_base",
            overlap=overlap,
            overlap_all=overlap_all,
            isolate_table=False,
        )
        builder = PreChunkBuilder(opts=opts)
        builder.add_element(Table("short"))
        assert builder.will_fit(Table("second")) is expected
        assert builder.will_fit(Text("second"))

    def it_considers_separator_length_when_computing_text_length_and_remaining_space(self):
        builder = PreChunkBuilder(opts=ChunkingOptions(max_characters=50))
        builder.add_element(Text("abcde"))
        builder.add_element(Text("fghij"))

        # -- ._text_length includes a separator ("\n\n", len==2) between each text-segment,
        # -- so 5 + 2 + 5 = 12 here, not 5 + 5 = 10
        assert builder._text_length == 12
        # -- ._remaining_space is reduced by the length (2) of the trailing separator which would
        # -- go between the current text and that of the next element if one was added.
        # -- So 50 - 12 - 2 = 36 here, not 50 - 12 = 38
        assert builder._remaining_space == 36


# ================================================================================================
# PRE-CHUNK SUBTYPES
# ================================================================================================


DIFFERING_HTML = (
    "<table>"
    + "".join(
        f"<tr><td>html{index:02d}</td><td>html{index + 10:02d}</td></tr>" for index in range(10)
    )
    + "</table>"
)


class DescribePreChunk:
    """Unit-test suite for `unstructured.chunking.base.PreChunk` objects."""

    @pytest.mark.parametrize("text", ["short", "one two three four"])
    def it_preserves_the_source_document_when_rebasing_a_table(
        self, text: str, word_overlap_counter_: Mock
    ) -> None:
        """Both the proposed prefix and the fallback belong to the table's document."""
        opts = _ByTitleChunkingOptions(
            max_tokens=4, tokenizer="cl100k_base", overlap=2, overlap_all=True, isolate_table=False
        )
        previous = PreChunk([Text("alpha beta")], "", opts, source_document=1)
        table = PreChunk([Table(text)], "", opts, source_document=1)
        rebased = table.with_overlap_from(previous)
        assert rebased.source_document == 1
        assert rebased._overlap_prefix == ("alpha beta" if text == "short" else "")

    @pytest.mark.parametrize(
        ("overlap", "overlap_all", "expected"),
        [(2, True, False), (0, True, True), (2, False, True)],
    )
    def it_does_not_recombine_two_table_prechunks_under_token_overlap(
        self, overlap: int, overlap_all: bool, expected: bool, word_overlap_counter_: Mock
    ):
        """The title combiner must not undo table separation with inter-chunk token overlap."""
        opts = _ByTitleChunkingOptions(
            max_tokens=20,
            tokenizer="cl100k_base",
            overlap=overlap,
            overlap_all=overlap_all,
            isolate_table=False,
        )
        first = PreChunk([Table("first")], "", opts)
        second = PreChunk([Table("second")], "", opts)
        narrative = PreChunk([Text("second")], "", opts)
        assert first.can_combine(second) is expected
        assert first.can_combine(narrative)

    @pytest.mark.parametrize(
        ("overlap_pfx", "texts", "other_overlap_pfx", "other_texts", "expected_value"),
        [
            # -- same elements, and overlap-prefix --
            ("foo", ["bar", "baz"], "foo", ["bar", "baz"], True),
            # -- same elements, no overlap-prefix --
            ("", ["bar", "baz"], "", ["bar", "baz"], True),
            # -- same elements, different overlap-prefix --
            ("foo", ["bar", "baz"], "fob", ["bar", "baz"], False),
            # -- different elements, same overlap-prefix --
            ("foo", ["bar", "baz"], "foo", ["bah", "dah"], False),
            # -- different elements, different overlap-prefix --
            ("", ["bar", "baz"], "foo", ["bah", "dah"], False),
        ],
    )
    def it_knows_when_it_is_equal_to_another_PreChunk_instance(
        self,
        overlap_pfx: str,
        texts: list[str],
        other_overlap_pfx: str,
        other_texts: list[str],
        expected_value: bool,
    ):
        opts = ChunkingOptions()
        pre_chunk = PreChunk([Text(t) for t in texts], overlap_prefix=overlap_pfx, opts=opts)
        other_pre_chunk = PreChunk(
            [Text(t) for t in other_texts], overlap_prefix=other_overlap_pfx, opts=opts
        )

        assert (pre_chunk == other_pre_chunk) is expected_value

    def and_it_knows_it_is_NOT_equal_to_an_object_that_is_not_a_PreChunk(self):
        pre_chunk = PreChunk([], overlap_prefix="", opts=ChunkingOptions())
        assert pre_chunk != 42

    def it_can_handle_element_with_none_as_text(self):
        pre_chunk = PreChunk(
            [Image(None), Text("hello")], overlap_prefix="", opts=ChunkingOptions()
        )
        assert pre_chunk._text == "hello"

    def it_can_chunk_elements_with_none_text_without_error(self):
        """Regression test for AttributeError when Image elements have None text."""
        pre_chunk = PreChunk(
            [Image(None), Text("hello world"), Image(None)],
            overlap_prefix="",
            opts=ChunkingOptions(),
        )

        # Should not raise AttributeError when generating chunks
        chunks = list(pre_chunk.iter_chunks())

        assert len(chunks) == 1
        assert chunks[0].text == "hello world"

    def it_yields_an_oversized_table_unchanged_when_skip_table_chunking_is_True(self):
        table_text = "cell " * 200  # 1000 chars, well above default max_characters=500
        table = Table(table_text.strip())
        opts = ChunkingOptions(max_characters=100, skip_table_chunking=True)
        pre_chunk = PreChunk([table], overlap_prefix="", opts=opts)

        chunks = list(pre_chunk.iter_chunks())

        assert len(chunks) == 1
        assert isinstance(chunks[0], Table)
        assert chunks[0] is table

    def it_splits_an_oversized_table_when_skip_table_chunking_is_False(self):
        table_text = "cell " * 200  # 1000 chars, well above max_characters=100
        table = Table(table_text.strip())
        opts = ChunkingOptions(max_characters=100, skip_table_chunking=False)
        pre_chunk = PreChunk([table], overlap_prefix="", opts=opts)

        chunks = list(pre_chunk.iter_chunks())

        assert len(chunks) > 1
        assert all(isinstance(c, TableChunk) for c in chunks)

    @pytest.mark.parametrize(
        ("max_characters", "combine_text_under_n_chars", "expected_value"),
        [
            # Will exactly fit:
            # - Prefix + separator + text = 20 + 2 + 50 = 72 < combine_text_under_n_chars
            # - pre_chunk + separator + next_pre_chunk_text = 72 + 2 + 26 = 100 <= max_characters
            (100, 73, True),
            # -- already exceeds combine_text_under_n_chars threshold --
            (100, 72, False),
            # -- would exceeds hard-max chunking-window threshold --
            (99, 73, False),
        ],
    )
    def it_knows_when_it_can_combine_itself_with_another_PreChunk_instance(
        self, max_characters: int, combine_text_under_n_chars: int, expected_value: bool
    ):
        """This allows `PreChunkCombiner` to operate without knowing `PreChunk` internals."""
        opts = ChunkingOptions(
            max_characters=max_characters,
            combine_text_under_n_chars=combine_text_under_n_chars,
            overlap=20,
            overlap_all=True,
        )
        pre_chunk = PreChunk(
            [Text("Lorem ipsum dolor sit amet consectetur adipiscing.")],  # len == 50
            overlap_prefix="e feugiat efficitur.",  # len == 20
            opts=opts,
        )
        next_pre_chunk = PreChunk(
            [Text("In rhoncus sum sed lectus.")],  # len == 26
            overlap_prefix="sectetur adipiscing.",  # len == 20 but shouldn't come into computation
            opts=opts,
        )

        assert pre_chunk.can_combine(next_pre_chunk) is expected_value

    @pytest.mark.parametrize(
        ("max_tokens", "combine_text_under_n_chars", "expected_value"),
        [
            # Will exactly fit:
            # - text = 7 tokens < combine_text_under_n_chars
            # - pre_chunk + separator + next_pre_chunk_text = 7 + 0 + 5 = 12 <= max_tokens
            (12, 8, True),
            # -- already exceeds the combine threshold, which is also counted in tokens --
            (12, 7, False),
            # -- would exceed the hard-max chunking-window threshold --
            (11, 8, False),
        ],
    )
    def it_measures_in_tokens_when_it_can_combine_itself_with_another_PreChunk_instance(
        self,
        max_tokens: int,
        combine_text_under_n_chars: int,
        expected_value: bool,
        word_token_counter_: Mock,
    ):
        """Both thresholds are token counts in token mode, not character counts.

        Measuring the text in characters here made `.can_combine()` answer `False` for every
        short pre-chunk, because even a handful of tokens is more characters than the token
        budget. `chunk_by_title()` then emitted one chunk per section.
        """
        opts = ChunkingOptions(
            max_tokens=max_tokens,
            tokenizer="cl100k_base",
            combine_text_under_n_chars=combine_text_under_n_chars,
        )
        pre_chunk = PreChunk(
            [Text("Lorem ipsum dolor sit amet consectetur adipiscing.")],  # -- 7 tokens, 50 chars
            overlap_prefix="",
            opts=opts,
        )
        next_pre_chunk = PreChunk(
            [Text("In rhoncus sum sed lectus.")],  # -- 5 tokens, 26 chars
            overlap_prefix="",
            opts=opts,
        )

        assert pre_chunk.can_combine(next_pre_chunk) is expected_value

    def it_does_not_combine_when_either_pre_chunk_contains_a_table(self):
        opts = ChunkingOptions(max_characters=500, combine_text_under_n_chars=500)
        text_pre_chunk = PreChunk([Text("hello")], overlap_prefix="", opts=opts)
        table_pre_chunk = PreChunk([Table("Heading\nCell text")], overlap_prefix="", opts=opts)

        assert text_pre_chunk.can_combine(table_pre_chunk) is False
        assert table_pre_chunk.can_combine(text_pre_chunk) is False

    def it_can_combine_itself_with_another_PreChunk_instance(self):
        """.combine() produces a new pre-chunk by appending the elements of `other_pre-chunk`.

        Note that neither the original or other pre_chunk are mutated.
        """
        opts = ChunkingOptions()
        pre_chunk = PreChunk(
            [
                Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
                Text("In rhoncus ipsum sed lectus porta volutpat."),
            ],
            overlap_prefix="feugiat efficitur.",
            opts=opts,
        )
        other_pre_chunk = PreChunk(
            [
                Text("Donec semper facilisis metus finibus malesuada."),
                Text("Vivamus magna nibh, blandit eu dui congue, feugiat efficitur velit."),
            ],
            overlap_prefix="porta volupat.",
            opts=opts,
        )

        new_pre_chunk = pre_chunk.combine(other_pre_chunk)

        # -- Combined pre-chunk contains all elements from both, in order. It gets the
        # -- overlap-prefix from the existing pre-chunk and the other overlap-prefix is discarded
        # -- (although it's still in there at the end of the first pre-chunk since that's where it
        # -- came from originally).
        assert new_pre_chunk == PreChunk(
            [
                Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
                Text("In rhoncus ipsum sed lectus porta volutpat."),
                Text("Donec semper facilisis metus finibus malesuada."),
                Text("Vivamus magna nibh, blandit eu dui congue, feugiat efficitur velit."),
            ],
            overlap_prefix="feugiat efficitur.",
            opts=opts,
        )
        # -- Neither pre-chunk used for combining is mutated, so we don't have to worry about who
        # -- else may have been given a reference to them.
        assert pre_chunk == PreChunk(
            [
                Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
                Text("In rhoncus ipsum sed lectus porta volutpat."),
            ],
            overlap_prefix="feugiat efficitur.",
            opts=opts,
        )
        assert other_pre_chunk == PreChunk(
            [
                Text("Donec semper facilisis metus finibus malesuada."),
                Text("Vivamus magna nibh, blandit eu dui congue, feugiat efficitur velit."),
            ],
            overlap_prefix="porta volupat.",
            opts=opts,
        )

    @pytest.mark.parametrize(
        ("text", "expected_value"),
        [
            # -- normally it splits exactly on overlap size  |------- 20 -------|
            ("In rhoncus ipsum sed lectus porta volutpat.", "ctus porta volutpat."),
            # -- but it strips leading and trailing whitespace when the tail includes it --
            ("In rhoncus ipsum sed lect us   portas volutpat.  ", "us portas volutpat."),
        ],
    )
    def it_computes_its_overlap_tail_for_use_in_inter_pre_chunk_overlap(
        self, text: str, expected_value: str
    ):
        pre_chunk = PreChunk(
            [Text(text)], overlap_prefix="", opts=ChunkingOptions(overlap=20, overlap_all=True)
        )
        assert pre_chunk.overlap_tail == expected_value

    def and_it_measures_that_overlap_tail_in_tokens_under_token_chunking(
        self, word_overlap_counter_: Mock
    ):
        """Like every other size under `max_tokens`, the overlap is a token count.

        Measuring this tail in characters made `overlap=8` carry eight characters (about two
        words) between two whole chunks, while the same option carried eight tokens across the
        split boundary of an oversized element.
        """
        opts = ChunkingOptions(max_tokens=200, tokenizer="cl100k_base", overlap=8, overlap_all=True)
        text = " ".join(f"word{index:02d}" for index in range(40))  # -- 40 tokens --
        pre_chunk = PreChunk([Text(text)], overlap_prefix="", opts=opts)

        assert pre_chunk.overlap_tail == "word32 word33 word34 word35 word36 word37 word38 word39"

    @pytest.mark.parametrize(("overlap", "overlap_all"), [(0, True), (8, False)])
    def it_does_not_measure_a_token_overlap_tail_when_inter_chunk_overlap_is_disabled(
        self, overlap: int, overlap_all: bool, word_overlap_counter_: Mock
    ):
        """Zero overlap and split-only overlap both leave whole chunks without a carried tail."""
        opts = ChunkingOptions(
            max_tokens=200, tokenizer="cl100k_base", overlap=overlap, overlap_all=overlap_all
        )
        pre_chunk = PreChunk([Text("one two three")], overlap_prefix="", opts=opts)

        assert pre_chunk.overlap_tail == ""
        word_overlap_counter_.assert_not_called()

    @pytest.mark.parametrize(
        ("elements", "expected_value"),
        [
            ([Text("one two three")], "one two three"),
            # -- a pre-chunk of elements that carry no text has nothing to carry over -- #
            ([Image(None)], ""),
        ],
    )
    def and_it_returns_its_whole_text_when_that_is_shorter_than_the_token_overlap(
        self, elements: list[Element], expected_value: str, word_overlap_counter_: Mock
    ):
        """Carry all available text when it fits, and nothing when there is no text."""
        opts = ChunkingOptions(max_tokens=200, tokenizer="cl100k_base", overlap=8, overlap_all=True)
        pre_chunk = PreChunk(elements, overlap_prefix="", opts=opts)

        assert pre_chunk.overlap_tail == expected_value

    @pytest.mark.parametrize(
        ("elements", "expected_value"),
        [
            # -- own text shorter than the overlap: all of it is handed on --
            ([Text("!")], "!"),
            ([Text("one two three")], "one two three"),
            (
                [Text(" ".join(f"word{index:02d}" for index in range(40)))],
                "word32 word33 word34 word35 word36 word37 word38 word39",
            ),
            # -- no output: the incoming prefix has not been used yet --
            ([Image(None)], "seven eight nine ten eleven twelve"),
        ],
    )
    def and_it_draws_that_token_overlap_tail_only_from_its_own_text(
        self, elements: list[Element], expected_value: str, word_overlap_counter_: Mock
    ):
        """Only a pre-chunk that emits nothing passes its incoming overlap through."""
        opts = ChunkingOptions(max_tokens=200, tokenizer="cl100k_base", overlap=8, overlap_all=True)
        pre_chunk = PreChunk(
            elements, overlap_prefix="seven eight nine ten eleven twelve", opts=opts
        )

        assert pre_chunk.overlap_tail == expected_value

    @pytest.mark.parametrize(
        ("elements", "expected_value"),
        [
            # -- the HTML says the same thing as the text, or there is no HTML --#
            (
                [
                    Table(
                        "one two three four",
                        metadata=ElementMetadata(
                            text_as_html="<table><tr><td>one two three four</td></tr></table>"
                        ),
                    )
                ],
                "three four",
            ),
            ([Table("one two three four")], "three four"),
            # -- HTML that cannot be parsed is no HTML: the text is what gets emitted --#
            (
                [Table("one two three four", metadata=ElementMetadata(text_as_html="not html"))],
                "three four",
            ),
            # -- the HTML says something else, but the table fits: its own text is emitted --#
            (
                [
                    Table(
                        "one two three four",
                        metadata=ElementMetadata(
                            text_as_html="<table><tr><td>visible one two</td></tr></table>"
                        ),
                    )
                ],
                "three four",
            ),
            # -- not a table on its own: the text of both elements is what gets emitted --#
            (
                [
                    Table(
                        "one two three four",
                        metadata=ElementMetadata(
                            text_as_html="<table><tr><td>visible one two</td></tr></table>"
                        ),
                    ),
                    Text("omega"),
                ],
                "four\n\nomega",
            ),
        ],
    )
    def and_it_hands_on_the_text_its_chunks_contain(
        self, elements: list[Element], expected_value: str, word_overlap_counter_: Mock
    ):
        """A table on its own hands on the tail of the text its chunks contain."""
        opts = ChunkingOptions(max_tokens=200, tokenizer="cl100k_base", overlap=2, overlap_all=True)
        pre_chunk = PreChunk(elements, overlap_prefix="", opts=opts)

        assert pre_chunk.overlap_tail == expected_value

    @pytest.mark.parametrize(
        ("table_kwargs", "max_tokens", "expected_value"),
        [
            # -- split from HTML saying something else: that HTML text is what the chunks hold --#
            ({"text_as_html": DIFFERING_HTML}, 16, "html09 html19"),
            # -- the same table when it fits: emitted with its own text --#
            ({"text_as_html": DIFFERING_HTML}, 400, "text18 text19"),
            # -- no HTML to split by --#
            ({}, 16, "text18 text19"),
            # -- a window too small for HTML chunks (under 15 tokens) falls back to text --#
            ({"text_as_html": DIFFERING_HTML}, 10, "text18 text19"),
            # -- a PowerPoint table whose HTML lacks some cell text falls back to text --#
            (
                {
                    "text_as_html": DIFFERING_HTML,
                    "filetype": FileType.PPTX.mime_type,
                },
                16,
                "text18 text19",
            ),
        ],
    )
    def and_it_follows_the_path_the_table_is_chunked_by(
        self,
        table_kwargs: dict[str, Any],
        max_tokens: int,
        expected_value: str,
        word_overlap_counter_: Mock,
    ):
        """The tail source follows the chunking path: HTML-split chunks or the table's own text."""
        opts = ChunkingOptions(
            max_tokens=max_tokens, tokenizer="cl100k_base", overlap=2, overlap_all=True
        )
        table = Table(
            " ".join(f"text{i:02d}" for i in range(20)), metadata=ElementMetadata(**table_kwargs)
        )
        pre_chunk = PreChunk([table], overlap_prefix="", opts=opts)

        assert pre_chunk.overlap_tail == expected_value

    @pytest.mark.parametrize(
        ("elements", "overlap_prefix", "expected_value"),
        [
            ([Text("foo"), Text("bar")], "bah da bing.", "bah da bing.\n\nfoo\n\nbar"),
            ([Text("foo"), PageBreak(""), Text("bar")], "da bang.", "da bang.\n\nfoo\n\nbar"),
            ([PageBreak(""), Text("foo")], "bah da boom.", "bah da boom.\n\nfoo"),
            ([Text("foo"), Text("bar"), PageBreak("")], "", "foo\n\nbar"),
        ],
    )
    def it_knows_the_concatenated_text_of_the_pre_chunk_to_help(
        self, elements: list[Text], overlap_prefix: str, expected_value: str
    ):
        """._text is the "joined" text of the pre-chunk elements.

        The text-segment contributed by each element is separated from the next by a blank line
        ("\n\n"). An element that contributes no text does not give rise to a separator.
        """
        pre_chunk = PreChunk(elements, overlap_prefix=overlap_prefix, opts=ChunkingOptions())
        assert pre_chunk._text == expected_value

    def it_preserves_whitespace_in_CodeSnippet_elements(self):
        """CodeSnippet elements should preserve their internal whitespace including newlines.

        This is important for code blocks where formatting (indentation, line breaks) is
        semantically meaningful.
        """
        code_text = "def hello():\n    print('Hello')\n    return True"
        pre_chunk = PreChunk([CodeSnippet(code_text)], overlap_prefix="", opts=ChunkingOptions())

        # The text should preserve newlines, not collapse them to spaces
        assert "\n" in pre_chunk._text
        assert pre_chunk._text == code_text

    def it_preserves_whitespace_in_CodeSnippet_when_mixed_with_other_elements(self):
        """CodeSnippet whitespace is preserved even when mixed with regular Text elements."""
        code_text = "for i in range(10):\n    print(i)"
        pre_chunk = PreChunk(
            [
                Text("Here is some code:"),
                CodeSnippet(code_text),
                Text("That was the code."),
            ],
            overlap_prefix="",
            opts=ChunkingOptions(),
        )

        # The combined text should have the code with preserved newlines
        assert "for i in range(10):\n    print(i)" in pre_chunk._text
        # Regular text elements are still joined with blank line separators
        assert "Here is some code:\n\n" in pre_chunk._text


# ================================================================================================
# CHUNKING HELPER/SPLITTERS
# ================================================================================================


class Describe_Chunker:
    """Unit-test suite for `unstructured.chunking.base._Chunker` objects."""

    def it_generates_a_single_chunk_from_its_elements_if_they_together_fit_in_window(self):
        elements = [
            Title("Introduction"),
            Text(
                "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed"
                " lectus porta volutpat.",
            ),
        ]
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)
        chunker = _Chunker(
            elements,
            text=(
                "e feugiat efficitur.\n\nIntroduction\n\nLorem ipsum dolor sit amet consectetur"
                " adipiscing elit. In rhoncus ipsum sed lectus porta volutpat."
            ),
            opts=opts,
        )

        chunk_iter = chunker._iter_chunks()

        chunk = next(chunk_iter)
        assert chunk == CompositeElement(
            "e feugiat efficitur.\n\nIntroduction\n\nLorem ipsum dolor sit amet consectetur"
            " adipiscing elit. In rhoncus ipsum sed lectus porta volutpat.",
        )
        assert chunk.metadata == chunker._consolidated_metadata
        assert chunk.metadata.orig_elements == elements
        # --
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def but_it_generates_split_chunks_when_its_single_element_exceeds_window_size(self):
        # -- Chunk-splitting only occurs when a *single* element is too big to fit in the window.
        # -- The pre-chunker will automatically isolate that element in a pre_chunk of its own.
        text = (
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor"
            " incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud"
            " exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat."
        )
        elements = [Text(text)]
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)
        chunker = _Chunker(elements, text=text, opts=opts)

        chunk_iter = chunker._iter_chunks()

        # -- Note that .metadata.orig_elements is the same single original element, "repeated" for
        # -- each text-split chunk.
        chunk = next(chunk_iter)
        assert chunk == CompositeElement(
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod"
            " tempor incididunt ut labore et dolore magna aliqua. Ut enim ad minim"
            " veniam, quis nostrud exercitation ullamco laboris nisi ut"
        )
        assert chunk.metadata == chunker._consolidated_metadata
        assert chunk.metadata.orig_elements == elements
        # --
        chunk = next(chunk_iter)
        assert chunk == CompositeElement("aliquip ex ea commodo consequat.")
        assert chunk.metadata.is_continuation
        assert chunk.metadata.orig_elements == elements
        # --
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def but_it_omits_orig_elements_when_the_split_element_is_too_large_to_repeat(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 100)
        text = (
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor"
            " incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud"
            " exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat."
        )
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)

        chunks = list(_Chunker([Text(text)], text=text, opts=opts)._iter_chunks())

        assert len(chunks) == 2
        assert all(chunk.metadata.orig_elements is None for chunk in chunks)
        assert "Omitting .metadata.orig_elements" in caplog.text

    def and_it_keeps_orig_elements_for_a_large_element_that_is_not_split(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 100)
        element = Text("Short text.", metadata=ElementMetadata(text_as_html="<p>" + "x" * 200))
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)

        chunks = list(_Chunker([element], text="Short text.", opts=opts)._iter_chunks())

        assert len(chunks) == 1
        assert chunks[0].metadata.orig_elements == [element]

    def and_it_keeps_orig_elements_when_several_elements_are_split_together(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # -- each element is under the limit; only their sum is over it --
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 400)
        elements = [
            Text("a" * 150, metadata=ElementMetadata(text_as_html="<p>" + "x" * 57)),
            Text("b" * 150, metadata=ElementMetadata(text_as_html="<p>" + "y" * 57)),
        ]
        text = "a" * 150 + "\n\n" + "b" * 150
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)

        chunks = list(_Chunker(elements, text=text, opts=opts)._iter_chunks())

        assert len(chunks) == 2
        assert all(chunk.metadata.orig_elements == elements for chunk in chunks)

    def and_it_keeps_orig_elements_when_an_over_window_text_still_forms_one_chunk(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # -- the trailing newline puts the text one character over the window, but the splitter
        # -- consumes it as a separator and produces a single chunk.
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 100)
        text = "x" * 200 + "\n"
        element = CodeSnippet(text)
        opts = ChunkingOptions(max_characters=200, include_orig_elements=True)

        chunks = list(_Chunker([element], text=text, opts=opts)._iter_chunks())

        assert len(chunks) == 1
        assert chunks[0].metadata.orig_elements == [element]

    def and_it_adds_the_is_continuation_flag_for_second_and_later_split_chunks(self):
        # --    |--------------------- 48 ---------------------|
        text = "'Lorem ipsum dolor' means 'Thank you very much'."
        metadata = ElementMetadata(
            category_depth=0,
            filename="foo.docx",
            languages=["lat"],
            parent_id="f87731e0",
        )
        elements = [Text(text, metadata=metadata)]

        chunk_iter = _Chunker.iter_chunks(elements, text, opts=ChunkingOptions(max_characters=20))

        assert [c.metadata.is_continuation for c in chunk_iter] == [None, True, True]

    def and_each_split_chunk_gets_its_own_enrichment_origins_dict(self):
        """Split chunks must not share `enrichment_origins`, an in-place-mutated dict-of-lists."""
        # --    |--------------------- 48 ---------------------|
        text = "'Lorem ipsum dolor' means 'Thank you very much'."
        metadata = ElementMetadata(
            enrichment_origins={"text": [{"type": "ocr", "provider": "p", "model": "m"}]},
        )
        elements = [Text(text, metadata=metadata)]

        chunks = list(_Chunker.iter_chunks(elements, text, opts=ChunkingOptions(max_characters=20)))

        # -- one head + two continuation chunks (the latter previously shared a single cached
        # -- metadata object, so they cross-mutated each other) --
        assert len(chunks) >= 3
        origins = [c.metadata.enrichment_origins for c in chunks]
        # -- a downstream additive enrichment mutating one chunk in place must not leak to others --
        origins[0]["text"].append({"type": "caption", "provider": "p2", "model": "m2"})
        assert all(o["text"] is not origins[0]["text"] for o in origins[1:])
        assert all(len(o["text"]) == 1 for o in origins[1:])

    def and_first_split_chunk_mutation_does_not_affect_lazily_produced_continuations(self):
        """The first yielded chunk must not be the mutable base for later continuation metadata."""
        # --    |--------------------- 48 ---------------------|
        text = "'Lorem ipsum dolor' means 'Thank you very much'."
        origin = {"type": "ocr", "provider": "p", "model": "m"}
        metadata = ElementMetadata(enrichment_origins={"text": [origin]})
        elements = [Text(text, metadata=metadata)]

        chunk_iter = _Chunker.iter_chunks(elements, text, opts=ChunkingOptions(max_characters=20))

        first_chunk = next(chunk_iter)
        first_chunk.metadata.enrichment_origins["text"].append(
            {"type": "caption", "provider": "p2", "model": "m2"}
        )
        second_chunk = next(chunk_iter)

        assert second_chunk.metadata.enrichment_origins == {"text": [origin]}

    def but_it_generates_no_chunks_when_the_pre_chunk_contains_no_text(self):
        metadata = ElementMetadata()

        chunk_iter = _Chunker.iter_chunks(
            [PageBreak("  ", metadata=metadata)],
            text="",
            opts=ChunkingOptions(),
        )

        with pytest.raises(StopIteration):
            next(chunk_iter)

    def and_it_generates_no_chunks_when_text_is_only_carried_overlap(self):
        chunk_iter = _Chunker.iter_chunks(
            [PageBreak("", metadata=ElementMetadata(page_number=1))],
            text="gamma",
            opts=ChunkingOptions(overlap=5, overlap_all=True),
            prefix_len=len("gamma\n\n"),
        )

        with pytest.raises(StopIteration):
            next(chunk_iter)

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    @pytest.mark.parametrize(
        "element_types",
        [
            pytest.param((Text, Text), id="empty-text"),
            pytest.param((PageBreak, PageBreak), id="page-breaks"),
            pytest.param((Text, PageBreak, Text), id="mixed"),
        ],
    )
    def it_emits_no_chunks_for_empty_text_and_page_breaks(self, chunker, element_types):
        elements = [
            cls("", metadata=ElementMetadata(page_number=page))
            for page, cls in enumerate(element_types, start=1)
        ]

        assert chunker(elements, include_orig_elements=True) == []

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_emits_no_empty_chunk_when_splitting_whitespace_only_code(self, chunker):
        """An intact code snippet keeps its whitespace. A split can leave no text at all."""
        code = CodeSnippet(" " * 8)

        assert [c.text for c in chunker([code], max_characters=8)] == [code.text]
        assert chunker([code], max_characters=7) == []

    @pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
    def it_skips_an_empty_first_split_of_an_indented_code_snippet(self, chunker):
        """Indentation can fill the whole first window without an overlap prefix."""
        code = CodeSnippet(" " * 8 + "return 42")

        chunks = chunker([code], max_characters=8)

        assert [chunk.text for chunk in chunks] == ["return", "42"]
        assert not chunks[0].metadata.is_continuation
        assert chunks[1].metadata.is_continuation

    @pytest.mark.parametrize(
        ("chunker", "extra_kwargs"),
        [
            pytest.param(chunk_elements, {}, id="basic"),
            pytest.param(chunk_by_title, {}, id="by-title"),
            pytest.param(
                chunk_by_title,
                {"combine_text_under_n_chars": 0, "multipage_sections": False},
                id="by-title-uncombined-pages",
            ),
        ],
    )
    def it_suppresses_overlap_only_page_break_chunks_while_preserving_next_overlap(
        self, chunker, extra_kwargs
    ):
        trailing = [
            Title("Alpha beta gamma", metadata=ElementMetadata(page_number=1)),
            PageBreak("", metadata=ElementMetadata(page_number=1)),
        ]
        trailing_chunks = chunker(
            trailing,
            new_after_n_chars=10,
            overlap=5,
            overlap_all=True,
            **extra_kwargs,
        )
        assert [(c.text, c.metadata.page_number) for c in trailing_chunks] == [
            ("Alpha beta gamma", 1)
        ]

        bridged = [
            *trailing,
            PageBreak("", metadata=ElementMetadata(page_number=2)),
            Title("Delta epsilon", metadata=ElementMetadata(page_number=3)),
        ]
        bridged_chunks = chunker(
            bridged,
            new_after_n_chars=10,
            overlap=5,
            overlap_all=True,
            **extra_kwargs,
        )
        assert [(c.text, c.metadata.page_number) for c in bridged_chunks] == [
            ("Alpha beta gamma", 1),
            ("gamma\n\nDelta epsilon", 3),
        ]

    def it_extracts_all_populated_metadata_values_from_the_elements_to_help(self):
        elements = [
            Title(
                "Lorem Ipsum",
                metadata=ElementMetadata(
                    category_depth=0,
                    filename="foo.docx",
                    languages=["lat"],
                    parent_id="f87731e0",
                ),
            ),
            Text(
                "'Lorem ipsum dolor' means 'Thank you very much' in Latin.",
                metadata=ElementMetadata(
                    category_depth=1,
                    filename="foo.docx",
                    image_path="sprite.png",
                    languages=["lat", "eng"],
                ),
            ),
        ]
        text = "Lorem Ipsum\n\n'Lorem ipsum dolor' means 'Thank you very much' in Latin."

        chunker = _Chunker(elements, text=text, opts=ChunkingOptions())

        assert chunker._all_metadata_values == {
            # -- scalar values are accumulated in a list in element order --
            "category_depth": [0, 1],
            # -- all values are accumulated, not only unique ones --
            "filename": ["foo.docx", "foo.docx"],
            # -- list-type fields produce a list of lists --
            "languages": [["lat"], ["lat", "eng"]],
            # -- fields that only appear in some elements are captured --
            "image_path": ["sprite.png"],
            "parent_id": ["f87731e0"],
            # -- A `None` value never appears, neither does a field-name with an empty list --
        }

    def but_it_discards_ad_hoc_metadata_fields_during_consolidation(self):
        metadata = ElementMetadata(
            category_depth=0,
            filename="foo.docx",
            languages=["lat"],
            parent_id="f87731e0",
        )
        metadata.coefficient = 0.62
        metadata_2 = ElementMetadata(
            category_depth=1,
            filename="foo.docx",
            image_path="sprite.png",
            languages=["lat", "eng"],
        )
        metadata_2.quotient = 1.74
        elements = [
            Title("Lorem Ipsum", metadata=metadata),
            Text("'Lorem ipsum dolor' means 'Thank you very much'.", metadata=metadata_2),
        ]
        text = "Lorem Ipsum\n\n'Lorem ipsum dolor' means 'Thank you very much' in Latin."

        chunker = _Chunker(elements, text=text, opts=ChunkingOptions())

        # -- ad-hoc fields "coefficient" and "quotient" do not appear --
        assert chunker._all_metadata_values == {
            "category_depth": [0, 1],
            "filename": ["foo.docx", "foo.docx"],
            "image_path": ["sprite.png"],
            "languages": [["lat"], ["lat", "eng"]],
            "parent_id": ["f87731e0"],
        }

    def and_it_adds_the_pre_chunk_elements_to_metadata_when_so_instructed(self):
        opts = ChunkingOptions(include_orig_elements=True)
        metadata = ElementMetadata(filename="foo.pdf")
        element = Title("Lorem Ipsum", metadata=metadata)
        element_2 = Text("'Lorem ipsum dolor' means 'Thank you very much'.", metadata=metadata)
        elements = [element, element_2]
        text = "Lorem Ipsum\n\n'Lorem ipsum dolor' means 'Thank you very much' in Latin."
        chunker = _Chunker(elements, text=text, opts=opts)

        consolidated_metadata = chunker._consolidated_metadata

        # -- pre-chunk elements are included as metadata --
        orig_elements = consolidated_metadata.orig_elements
        assert orig_elements is not None
        assert orig_elements == [element, element_2]
        # -- and they are the exact instances, not copies --
        assert orig_elements[0] is element
        assert orig_elements[1] is element_2

    def it_forms_ElementMetadata_constructor_kwargs_by_applying_consolidation_strategies(self):
        """._meta_kwargs is used like `ElementMetadata(**self._meta_kwargs)` to construct metadata.

        Only non-None fields should appear in the dict and each field value should be the
        consolidation of the values across the pre_chunk elements.
        """
        elements = [
            PageBreak(""),
            Title(
                "Lorem Ipsum",
                metadata=ElementMetadata(
                    filename="foo.docx",
                    # -- category_depth has DROP strategy so doesn't appear in result --
                    category_depth=0,
                    emphasized_text_contents=["Lorem", "Ipsum"],
                    emphasized_text_tags=["b", "i"],
                    languages=["lat"],
                ),
            ),
            Text(
                "'Lorem ipsum dolor' means 'Thank you very much' in Latin.",
                metadata=ElementMetadata(
                    # -- filename change doesn't happen IRL but demonstrates FIRST strategy --
                    filename="bar.docx",
                    # -- emphasized_text_contents has LIST_CONCATENATE strategy, so "Lorem"
                    # -- appears twice in consolidated-meta (as it should) and length matches
                    # -- that of emphasized_text_tags both before and after consolidation.
                    emphasized_text_contents=["Lorem", "ipsum"],
                    emphasized_text_tags=["i", "b"],
                    # -- languages has LIST_UNIQUE strategy, so "lat(in)" appears only once --
                    languages=["eng", "lat"],
                ),
            ),
        ]
        text = "Lorem Ipsum\n\n'Lorem ipsum dolor' means 'Thank you very much' in Latin."
        chunker = _Chunker(elements, text=text, opts=ChunkingOptions())

        meta_kwargs = chunker._meta_kwargs

        assert meta_kwargs == {
            "filename": "foo.docx",
            "emphasized_text_contents": ["Lorem", "Ipsum", "Lorem", "ipsum"],
            "emphasized_text_tags": ["b", "i", "i", "b"],
            "languages": ["lat", "eng"],
        }

    def and_it_takes_no_metadata_from_a_page_break(self):
        """A page-break that opens a pre-chunk does not give the chunk the page it ends."""
        elements = [
            PageBreak("", metadata=ElementMetadata(page_number=1)),
            Title("Slide two", metadata=ElementMetadata(page_number=2)),
            Text("Body of slide two.", metadata=ElementMetadata(page_number=2)),
        ]
        chunker = _Chunker(elements, text="Slide two\n\nBody of slide two.", opts=ChunkingOptions())

        assert chunker._meta_kwargs["page_number"] == 2

    def and_it_merges_and_dedupes_enrichment_origins_across_elements(self):
        """enrichment_origins has DICT_LIST_UNIQUE: union keys, concat+dedupe per-key records."""
        shared = {"type": "enrichment_shared", "provider": "a", "model": "m"}
        elements = [
            Title(
                "Lorem Ipsum",
                metadata=ElementMetadata(
                    enrichment_origins={
                        "text": [
                            {"type": "enrichment_foo", "provider": "a", "model": "m"},
                            shared,
                        ]
                    },
                ),
            ),
            Text(
                "Lorem ipsum dolor.",
                metadata=ElementMetadata(
                    enrichment_origins={
                        "text": [
                            {"type": "enrichment_bar", "provider": "a", "model": "m"},
                            dict(shared),  # -- identical record, must collapse to one --
                        ]
                    },
                ),
            ),
        ]
        chunker = _Chunker(
            elements, text="Lorem Ipsum\n\nLorem ipsum dolor.", opts=ChunkingOptions()
        )

        assert chunker._meta_kwargs["enrichment_origins"] == {
            "text": [
                {"type": "enrichment_foo", "provider": "a", "model": "m"},
                shared,
                {"type": "enrichment_bar", "provider": "a", "model": "m"},
            ]
        }

    def it_computes_the_original_elements_list_to_help(self):
        opts = ChunkingOptions(include_orig_elements=True)
        element = Title("Introduction")
        element_2 = Text("Lorem ipsum dolor sit amet consectetur adipiscing elit.")
        element_3 = CompositeElement(
            "In rhoncus ipsum sed lectus porta volutpat.",
            metadata=ElementMetadata(orig_elements=[Text("Porta volupat.")]),
        )
        elements = [element, element_2, element_3]
        text = (
            "Introduction\n\nLorem ipsum dolor sit amet consectetur adipiscing elit.\n\nIn"
            " rhoncus ipsum sed lectus porta volutpat."
        )
        chunker = _Chunker(elements, text=text, opts=opts)

        orig_elements = chunker._orig_elements

        # -- all elements of pre-chunk are included --
        assert orig_elements == [element, element_2, element_3]
        # -- orig_elements that are chunks (having orig-elements of their own) are copied and the
        # -- copy is stripped of its `.metadata.orig_elements` to prevent a recursive data
        # -- structure that nests orig_elements within orig_elements.
        assert orig_elements[0] is element
        assert orig_elements[2] is not element_3
        assert orig_elements[2].metadata.orig_elements is None
        # -- computation is only on first call, all chunks get exactly the same orig-elements --
        assert chunker._orig_elements is orig_elements

    def it_does_not_mutate_the_callers_original_element_when_stripping_orig_elements(self):
        """The elements passed in don't belong to `_Chunker`; it must not mutate them."""
        opts = ChunkingOptions(include_orig_elements=True)
        inner = Text("Porta volupat.")
        element = CompositeElement(
            "In rhoncus ipsum sed lectus porta volutpat.",
            metadata=ElementMetadata(orig_elements=[inner]),
        )
        chunker = _Chunker([element], text=element.text, opts=opts)

        chunker._orig_elements

        # -- the caller's own element must still have its original `.orig_elements` value --
        assert element.metadata.orig_elements == [inner]


class Describe_TableChunker:
    """Unit-test suite for `unstructured.chunking.base._TableChunker` objects."""

    HTML_TABLE_1 = (
        "<table>\n"
        "<tr><td>Header Col 1   </td><td>Header Col 2  </td></tr>\n"
        "<tr><td>Lorem ipsum    </td><td>A Link example</td></tr>\n"
        "<tr><td>Consectetur    </td><td>adipiscing elit</td></tr>\n"
        "<tr><td>Nunc aliquam   </td><td>id enim nec molestie</td></tr>\n"
        "</table>"
    )
    TEXT_TABLE_1 = (
        "Header Col 1   Header Col 2\n"
        "Lorem ipsum    A Link example\n"
        "Consectetur    adipiscing elit\n"
        "Nunc aliquam   id enim nec molestie"
    )
    HTML_TABLE_2 = (
        "<table>\n"
        "<tr><td>Name          </td><td>Occupation              </td></tr>\n"
        "<tr><td>Alice Johnson </td><td>Software Engineer       </td></tr>\n"
        "<tr><td>Bob Williams  </td><td>Data Scientist          </td></tr>\n"
        "<tr><td>Charlie Brown </td><td>Product Manager         </td></tr>\n"
        "</table>"
    )
    TEXT_TABLE_2 = (
        "Name           Occupation\n"
        "Alice Johnson  Software Engineer\n"
        "Bob Williams   Data Scientist\n"
        "Charlie Brown  Product Manager"
    )

    @staticmethod
    def _table_chunks(
        table_text: str,
        table_html: str,
        max_characters: int,
        *,
        repeat_table_headers: bool | None = None,
    ) -> list[Table | TableChunk]:
        kwargs: dict[str, Any] = {"max_characters": max_characters}
        if repeat_table_headers is not None:
            kwargs["repeat_table_headers"] = repeat_table_headers
        opts = ChunkingOptions(**kwargs)
        table = Table(table_text, metadata=ElementMetadata(text_as_html=table_html))
        return list(_TableChunker.iter_chunks(table, overlap_prefix="", opts=opts))

    @staticmethod
    def _row_texts(table_html: str) -> list[str]:
        html_table = HtmlTable.from_html_text(table_html)
        return [" ".join(row.iter_cell_texts()) for row in html_table.iter_rows()]

    @pytest.mark.parametrize(
        ("table_html", "expected_header_row_count"),
        [
            pytest.param(
                (
                    "<table>"
                    "<tr><td>Body A</td><td>Body B</td></tr>"
                    "<tr><td>Body C</td><td>Body D</td></tr>"
                    "</table>"
                ),
                0,
                id="no-headers",
            ),
            pytest.param(
                (
                    "<table>"
                    "<tr><th>Header A</th><th>Header B</th></tr>"
                    "<tr><td>Body A</td><td>Body B</td></tr>"
                    "</table>"
                ),
                1,
                id="single-leading-header-row",
            ),
            pytest.param(
                (
                    "<table>"
                    "<tr><th>Header A</th><th>Header B</th></tr>"
                    "<tr><th>Subheader A</th><th>Subheader B</th></tr>"
                    "<tr><td>Body A</td><td>Body B</td></tr>"
                    "</table>"
                ),
                2,
                id="multiple-leading-header-rows",
            ),
            pytest.param(
                (
                    "<table>"
                    "<thead>"
                    "<tr><td>Header A</td><td>Header B</td></tr>"
                    "<tr><td>Header C</td><td>Header D</td></tr>"
                    "</thead>"
                    "<tbody>"
                    "<tr><td>Body A</td><td>Body B</td></tr>"
                    "</tbody>"
                    "</table>"
                ),
                2,
                id="thead-rows-are-headers",
            ),
            pytest.param(
                (
                    "<table>"
                    "<tr><th>Header A</th><th>Header B</th></tr>"
                    "<tr><td>Body A</td><td>Body B</td></tr>"
                    "<tr><th>Later Th A</th><th>Later Th B</th></tr>"
                    "</table>"
                ),
                1,
                id="later-th-row-is-not-promoted",
            ),
        ],
    )
    def it_detects_contiguous_leading_header_rows(
        self, table_html: str, expected_header_row_count: int
    ):
        table_chunker = _TableChunker(
            Table("header detection fixture", metadata=ElementMetadata(text_as_html=table_html)),
            overlap_prefix="",
            opts=ChunkingOptions(max_characters=500),
        )

        assert table_chunker._leading_header_row_count == expected_header_row_count

    def and_it_keeps_the_first_chunk_unchanged_when_header_repetition_is_enabled(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )
        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=False,
        )

        assert len(repeated_header_chunks) >= 2
        assert len(baseline_chunks) >= 2
        assert repeated_header_chunks[0].text == baseline_chunks[0].text
        assert (
            repeated_header_chunks[0].metadata.text_as_html
            == baseline_chunks[0].metadata.text_as_html
        )
        # -- second and later chunks should differ because only continuation chunks get repeated
        # -- headers.
        assert repeated_header_chunks[1].text != baseline_chunks[1].text
        assert (
            repeated_header_chunks[1].metadata.text_as_html
            != baseline_chunks[1].metadata.text_as_html
        )

    def and_it_prepends_detected_header_rows_to_each_non_initial_chunk(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )
        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        header_text_prefix = "Header A Header B Subhead A Subhead B "
        header_html_prefix = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
        )
        assert len(chunks) >= 2
        for chunk in chunks[1:]:
            assert chunk.text.startswith(header_text_prefix)
            assert chunk.metadata.text_as_html.startswith(header_html_prefix)

    def and_it_preserves_header_semantics_on_carried_header_rows(self):
        source_table_html = (
            "<table>"
            "<thead>"
            "<tr><th scope='col'>Region</th><th scope='col'>Quarter</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest Territory</td><td>Q1 FY2026</td></tr>"
            "<tr><td>Southwest Territory</td><td>Q2 FY2026</td></tr>"
            "<tr><td>Midwest Territory</td><td>Q3 FY2026</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Region Quarter\n"
            "Northwest Territory Q1 FY2026\n"
            "Southwest Territory Q2 FY2026\n"
            "Midwest Territory Q3 FY2026"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=source_table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        assert len(chunks) == 3
        source_table = fragment_fromstring(source_table_html)
        assert source_table.xpath(".//thead")
        assert source_table.xpath(".//th")

        continuation_html = chunks[1].metadata.text_as_html
        assert continuation_html is not None
        continuation_table = fragment_fromstring(continuation_html)
        assert continuation_table.xpath("./thead")
        assert continuation_table.xpath("./thead/tr[1]/th/text()") == ["Region", "Quarter"]
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@scope") == ["col"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@scope") == ["col"]
        assert continuation_table.xpath("./thead/tr[1]/td") == []
        assert continuation_table.xpath("./tr[1]/td/text()") == ["Southwest Territory", "Q2 FY2026"]
        assert continuation_table.xpath("./tr[1]/th") == []

    @pytest.mark.parametrize(
        "payload",
        [
            '<img src="x" onerror="alert(1)">',
            '<svg onload="alert(1)"></svg>',
            '<a href="javascript:alert(1)">x</a>',
            '<span onmouseover="alert(1)">x</span>',
            "<script>alert(1)</script>",
        ],
    )
    def it_never_emits_a_script_vector_from_the_header_into_any_chunk(self, payload: str):
        table_html = (
            f"<table><thead><tr><th>{payload}Region</th><th>Sales</th></tr></thead><tbody>"
            + "".join(f"<tr><td>Territory {i}</td><td>Q{i} FY2026</td></tr>" for i in range(12))
            + "</tbody></table>"
        )
        table_text = "Region Sales " + " ".join(f"Territory {i} Q{i} FY2026" for i in range(12))

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=80,
            repeat_table_headers=True,
        )

        assert len(chunks) > 2
        for chunk in chunks:
            html = chunk.metadata.text_as_html
            assert html is not None
            assert "Region" in html
            for marker in ("onerror", "onload", "onmouseover", "javascript:", "<script"):
                assert marker not in html

    def and_it_preserves_source_header_row_html_for_carried_rows(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr data-role='header-row'>"
            "<th scope='col' abbr='region-code' rowspan='2'>Region</th>"
            "<td class='sales-cell' data-k='1' colspan='2' headers='sales-header'>"
            "<img src='chart.svg' alt='Chart icon'/>"
            "<span> Sales</span>"
            "<table><tr><td>Nested Value</td></tr></table>"
            "</td>"
            "</tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest Territory</td><td>Q1 FY2026</td></tr>"
            "<tr><td>Southwest Territory</td><td>Q2 FY2026</td></tr>"
            "<tr><td>Midwest Territory</td><td>Q3 FY2026</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Region Sales Nested Value\n"
            "Northwest Territory Q1 FY2026\n"
            "Southwest Territory Q2 FY2026\n"
            "Midwest Territory Q3 FY2026"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=80,
            repeat_table_headers=True,
        )

        # -- Region's rowspan="2" legitimately reaches into Northwest's row, its own group, so
        # -- both land in the leading chunk together --
        assert len(chunks) == 3
        original_html = chunks[0].metadata.text_as_html
        assert original_html is not None
        original_table = fragment_fromstring(original_html)
        assert original_table.xpath("./tr[1]/td[1]/@rowspan") == ["2"]

        continuation_html = chunks[1].metadata.text_as_html
        assert continuation_html is not None
        continuation_table = fragment_fromstring(continuation_html)

        assert continuation_table.xpath("./thead/tr[1]/@data-role") == ["header-row"]
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@scope") == ["col"]
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@abbr") == ["region-code"]
        # -- only one header row is ever prepended, so a repeated copy's rowspan="2" -- which
        # -- would otherwise reach into the continuation's own body row -- is clipped away --
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@rowspan") == []
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@class") == ["sales-cell"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@data-k") == ["1"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@colspan") == ["2"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@headers") == ["sales-header"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/img/@src") == ["chart.svg"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/img/@alt") == ["Chart icon"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]//table/tr/td/text()") == [
            "Nested Value"
        ]
        assert continuation_table.xpath("./thead/tr[1]/td") == []

        [reconstructed] = reconstruct_table_from_chunks(chunks)
        assert reconstructed.text.count("Nested") == 1

    def and_it_preserves_non_text_only_carried_header_cells(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr>"
            "<th>Region</th>"
            "<th><img src='status.svg' alt='Status icon'/></th>"
            "</tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest Territory</td><td>Open</td></tr>"
            "<tr><td>Southwest Territory</td><td>Closed</td></tr>"
            "<tr><td>Midwest Territory</td><td>Pending</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Region\n"
            "Northwest Territory Open\n"
            "Southwest Territory Closed\n"
            "Midwest Territory Pending"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        assert len(chunks) >= 2
        continuation_html = chunks[1].metadata.text_as_html
        assert continuation_html is not None
        continuation_table = fragment_fromstring(continuation_html)

        assert continuation_table.xpath("./thead")
        assert continuation_table.xpath("./thead/tr[1]/th[2]/img/@src") == ["status.svg"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/img/@alt") == ["Status icon"]
        assert "<th/>" not in continuation_html

    def and_it_preserves_colspan_and_rowspan_in_the_first_chunk_header_rows(self):
        # -- regression: col/row-span on header cells must survive in the first chunk the same way
        # -- they do in continuation chunks.
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th rowspan='2'>Region</th><th colspan='2'>Sales</th></tr>"
            "<tr><th>Q1</th><th>Q2</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest</td><td>100</td><td>150</td></tr>"
            "<tr><td>Southwest</td><td>200</td><td>250</td></tr>"
            "<tr><td>Midwest</td><td>300</td><td>350</td></tr>"
            "<tr><td>Northeast</td><td>400</td><td>450</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Region Sales Q1 Q2\n"
            "Northwest 100 150\n"
            "Southwest 200 250\n"
            "Midwest 300 350\n"
            "Northeast 400 450"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=80,
            repeat_table_headers=True,
        )

        assert len(chunks) >= 2
        first_html = chunks[0].metadata.text_as_html
        assert first_html is not None
        first_table = fragment_fromstring(first_html)

        # -- first chunk header rows keep the structural span attributes --
        assert first_table.xpath("./tr[1]/td[1]/@rowspan") == ["2"]
        assert first_table.xpath("./tr[1]/td[2]/@colspan") == ["2"]

        # -- and the same attributes remain on the repeated headers of continuation chunks --
        continuation_table = fragment_fromstring(chunks[1].metadata.text_as_html)
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@rowspan") == ["2"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@colspan") == ["2"]

    def and_it_keeps_compactified_contracts_for_non_header_body_cells(self):
        table_html = (
            "<table>"
            "<thead><tr><th scope='col'>Region</th><th scope='col'>Sales</th></tr></thead>"
            "<tbody>"
            "<tr><td class='region-cell'>Northwest Territory</td>"
            "<td data-origin='crm'>1200</td></tr>"
            "<tr><td class='region-cell'>Southwest Territory</td>"
            "<td data-origin='crm'>1400</td></tr>"
            "<tr><td class='region-cell'>Midwest Territory</td>"
            "<td data-origin='crm'>1600</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Region Sales\n"
            "Northwest Territory 1200\n"
            "Southwest Territory 1400\n"
            "Midwest Territory 1600"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        assert len(chunks) >= 2
        for chunk in chunks:
            assert chunk.metadata.text_as_html is not None
            chunk_table = fragment_fromstring(chunk.metadata.text_as_html)
            assert chunk_table.xpath("./tr/td/@class") == []
            assert chunk_table.xpath("./tr/td/@data-origin") == []

        continuation_table = fragment_fromstring(chunks[1].metadata.text_as_html)
        assert continuation_table.xpath("./thead/tr[1]/th[1]/@scope") == ["col"]
        assert continuation_table.xpath("./thead/tr[1]/th[2]/@scope") == ["col"]

    def and_it_records_carried_over_header_row_counts_on_split_chunks(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )
        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )
        opt_out_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=False,
        )

        assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
            0,
            2,
            2,
            2,
        ]
        assert [c.metadata.num_carried_over_header_rows for c in opt_out_chunks] == [0, 0]

    def and_it_cascades_header_carry_forward_across_three_or_more_continuation_chunks(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )
        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        header_text_prefix = "Header A Header B Subhead A Subhead B "
        continuation_body_texts = [
            chunk.text.removeprefix(header_text_prefix) for chunk in chunks[1:]
        ]

        assert len(chunks) == 4
        assert continuation_body_texts == ["Body 2 Bravo", "Body 3 Charlie", "Body 4 Delta"]

    def and_it_preserves_body_rows_without_drop_duplication_or_reordering(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        expected_header_rows = ["Header A Header B", "Subhead A Subhead B"]
        expected_body_rows = ["Body 1 Alpha", "Body 2 Bravo", "Body 3 Charlie", "Body 4 Delta"]
        observed_body_rows: list[str] = []

        assert len(chunks) == 4
        for chunk in chunks:
            row_texts = self._row_texts(chunk.metadata.text_as_html or "")
            assert row_texts[:2] == expected_header_rows
            observed_body_rows.extend(row_texts[2:])

        assert observed_body_rows == expected_body_rows

    def and_it_matches_legacy_non_repeating_behavior_when_header_repetition_is_opted_out(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=False,
        )

        assert [(chunk.text, chunk.metadata.text_as_html) for chunk in chunks] == [
            (
                "Header A Header B Subhead A Subhead B Body 1 Alpha",
                "<table>"
                "<tr><td>Header A</td><td>Header B</td></tr>"
                "<tr><td>Subhead A</td><td>Subhead B</td></tr>"
                "<tr><td>Body 1</td><td>Alpha</td></tr>"
                "</table>",
            ),
            (
                "Body 2 Bravo Body 3 Charlie Body 4 Delta",
                "<table>"
                "<tr><td>Body 2</td><td>Bravo</td></tr>"
                "<tr><td>Body 3</td><td>Charlie</td></tr>"
                "<tr><td>Body 4</td><td>Delta</td></tr>"
                "</table>",
            ),
        ]

    def and_it_handles_exact_fit_and_near_boundary_continuation_windows(self):
        header_text = "H" * 30
        row_1 = "A" * 29
        row_2 = "B" * 29
        row_3 = "C" * 29
        table_html = (
            "<table>"
            f"<tr><th>{header_text}</th></tr>"
            f"<tr><td>{row_1}</td></tr>"
            f"<tr><td>{row_2}</td></tr>"
            f"<tr><td>{row_3}</td></tr>"
            "</table>"
        )
        table_text = "\n".join((header_text, row_1, row_2, row_3))

        exact_fit_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=60,
            repeat_table_headers=True,
        )
        near_boundary_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=59,
            repeat_table_headers=True,
        )

        header_text_prefix = f"{header_text} "
        assert len(exact_fit_chunks) == 3
        assert exact_fit_chunks[1].text == f"{header_text_prefix}{row_2}"
        assert exact_fit_chunks[2].text == f"{header_text_prefix}{row_3}"
        assert all(len(chunk.text) <= 59 for chunk in near_boundary_chunks)
        assert [chunk.metadata.num_carried_over_header_rows for chunk in near_boundary_chunks] == [
            0
        ] * len(near_boundary_chunks)

    def but_it_falls_back_to_non_repeating_behavior_when_header_rows_are_pathologically_large(self):
        pathological_header = "H" * 31
        table_html = (
            "<table>"
            f"<tr><th>{pathological_header}</th></tr>"
            "<tr><td>Body chunk one text</td></tr>"
            "<tr><td>Body chunk two text</td></tr>"
            "<tr><td>Body chunk three text</td></tr>"
            "</table>"
        )
        table_text = (
            f"{pathological_header}\n"
            "Body chunk one text\n"
            "Body chunk two text\n"
            "Body chunk three text"
        )

        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=60,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=60,
            repeat_table_headers=False,
        )

        assert len(repeated_header_chunks) >= 2
        assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
            (c.text, c.metadata.text_as_html) for c in baseline_chunks
        ]

    def and_it_does_not_repeat_headers_whose_combined_text_is_pathologically_large(self):
        body = "x" * 10_000

        for max_characters, header_a, header_b in (
            (500, "A" * 248, "B" * 249),
            (100, "A" * 37, "B" * 37),
            (100, "A" * 33, "B" * 33),
            (120, "A" * 42, "B" * 42),
            (60, "A" * 25, "B" * 25),
        ):
            table_html = (
                "<table><thead>"
                f"<tr><th>{header_a}</th></tr>"
                f"<tr><th>{header_b}</th></tr>"
                "</thead><tbody>"
                f"<tr><td>{body}</td></tr>"
                "</tbody></table>"
            )
            table_text = f"{header_a}\n{header_b}\n{body}"

            repeated_header_chunks = self._table_chunks(
                table_text=table_text,
                table_html=table_html,
                max_characters=max_characters,
                repeat_table_headers=True,
            )
            baseline_chunks = self._table_chunks(
                table_text=table_text,
                table_html=table_html,
                max_characters=max_characters,
                repeat_table_headers=False,
            )

            assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
                (c.text, c.metadata.text_as_html) for c in baseline_chunks
            ]
            assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
                0
            ] * len(repeated_header_chunks)
            assert "".join(
                "".join(table.xpath(".//td//text()"))
                for table in (
                    fragment_fromstring(c.metadata.text_as_html or "")
                    for c in repeated_header_chunks
                )
            ).endswith(body)

    def and_it_does_not_repeat_sparse_headers_with_pathologically_large_markup(self):
        body_rows = "".join(f"<tr><td>{'x' * 450}</td></tr>" for _ in range(20))
        table_html = (
            "<table><thead><tr><th>H</th>"
            f"{'<th/>' * 1_000}"
            f"</tr></thead><tbody>{body_rows}</tbody></table>"
        )
        table_text = "H " + " ".join("x" * 450 for _ in range(20))

        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=500,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=500,
            repeat_table_headers=False,
        )

        assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
            (c.text, c.metadata.text_as_html) for c in baseline_chunks
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
            0
        ] * len(repeated_header_chunks)

    def and_it_reserves_space_for_the_longest_single_character_html_escape(self):
        header_a = "A" * 55
        header_b = "B" * 56
        for body_char in "&<'\"":
            body = body_char * 1_000
            table_html = (
                "<table><thead>"
                f"<tr><th>{header_a}</th></tr><tr><th>{header_b}</th></tr>"
                f"</thead><tbody><tr><td>{html_stdlib.escape(body)}</td></tr></tbody></table>"
            )
            table_text = f"{header_a} {header_b} {body}"

            repeated_header_chunks = self._table_chunks(
                table_text=table_text,
                table_html=table_html,
                max_characters=150,
                repeat_table_headers=True,
            )
            baseline_chunks = self._table_chunks(
                table_text=table_text,
                table_html=table_html,
                max_characters=150,
                repeat_table_headers=False,
            )

            assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
                (c.text, c.metadata.text_as_html) for c in baseline_chunks
            ]
            assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
                0
            ] * len(repeated_header_chunks)

    def and_it_does_not_starve_an_oversized_header_cell_bound_to_body_rows(self):
        header_a = "H" * 58
        header_b = "G" * 31
        body_a = "a" * 29
        body_b = "b" * 29
        table_html = (
            "<table><thead>"
            f'<tr><th rowspan="4">{header_a}</th></tr>'
            f"<tr><th>{header_b}</th></tr>"
            "</thead><tbody>"
            f"<tr><td>{body_a}</td></tr><tr><td>{body_b}</td></tr>"
            "</tbody></table>"
        )
        table_text = " ".join((header_a, header_b, body_a, body_b))

        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=120,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=120,
            repeat_table_headers=False,
        )

        assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
            (c.text, c.metadata.text_as_html) for c in baseline_chunks
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
            0
        ] * len(repeated_header_chunks)

    @pytest.mark.parametrize("rowspan", ["5", "0"])
    def and_it_does_not_starve_header_rows_covered_by_an_incoming_rowspan(self, rowspan: str):
        header_a = "H"
        header_b = "A" * 35
        header_c = "B" * 35
        body_a = "x" * 20
        body_b = "y" * 20
        table_html = (
            "<table>"
            f'<tr><th rowspan="{rowspan}">{header_a}</th></tr>'
            f"<tr><th>{header_b}</th></tr><tr><th>{header_c}</th></tr>"
            f"<tr><td>{body_a}</td></tr><tr><td>{body_b}</td></tr>"
            "</table>"
        )
        table_text = " ".join((header_a, header_b, header_c, body_a, body_b))

        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=100,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=100,
            repeat_table_headers=False,
        )

        assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
            (c.text, c.metadata.text_as_html) for c in baseline_chunks
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
            0
        ] * len(repeated_header_chunks)

    @pytest.mark.parametrize("reduced_budget", range(39, 45))
    def and_it_requires_room_for_two_maximally_escaped_characters(self, reduced_budget: int):
        max_characters = 160
        header_a = "A" * 59
        header_b = "B" * (max_characters - reduced_budget - 61)
        body = "'" * 1_000
        table_html = (
            "<table><thead>"
            f"<tr><th>{header_a}</th></tr><tr><th>{header_b}</th></tr>"
            f"</thead><tbody><tr><td>{html_stdlib.escape(body)}</td></tr></tbody></table>"
        )
        table_text = f"{header_a} {header_b} {body}"

        repeated_header_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=max_characters,
            repeat_table_headers=True,
        )
        baseline_chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=max_characters,
            repeat_table_headers=False,
        )

        assert [(c.text, c.metadata.text_as_html) for c in repeated_header_chunks] == [
            (c.text, c.metadata.text_as_html) for c in baseline_chunks
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated_header_chunks] == [
            0
        ] * len(repeated_header_chunks)
        assert "".join(c.text for c in repeated_header_chunks).count("'") == len(body)

    def and_it_repeats_headers_when_two_maximally_escaped_characters_fit(self):
        header_a = "A" * 59
        header_b = "B" * 54
        body = "'" * 100
        chunks = self._table_chunks(
            table_text=f"{header_a} {header_b} {body}",
            table_html=(
                "<table><thead>"
                f"<tr><th>{header_a}</th></tr><tr><th>{header_b}</th></tr>"
                f"</thead><tbody><tr><td>{html_stdlib.escape(body)}</td></tr></tbody></table>"
            ),
            max_characters=160,
            repeat_table_headers=True,
        )

        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0] + [2] * (
            len(chunks) - 1
        )
        assert all(c.text.count("'") >= 2 for c in chunks[1:])

    def and_it_accounts_for_whitespace_between_maximally_escaped_characters(self):
        header_a = "A" * 59
        header_b = "B" * 54
        body = ("' " * 1_000).strip()
        table_html = (
            "<table><thead>"
            f"<tr><th>{header_a}</th></tr><tr><th>{header_b}</th></tr>"
            f"</thead><tbody><tr><td>{html_stdlib.escape(body)}</td></tr></tbody></table>"
        )
        table_text = f"{header_a} {header_b} {body}"

        repeated = self._table_chunks(table_text, table_html, 160, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 160, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)

    def and_it_does_not_degrade_a_first_fragment_rowspan_for_the_continuation_budget(self):
        header_a = "H" * 20
        header_b = "X" * 15
        header_c = "G" * 30
        table_html = (
            f'<table><tbody><tr><th rowspan="6">{header_a}</th><th>{header_b}</th></tr>'
            f"<tr><th>{header_c}</th></tr>"
            + "".join(f"<tr><td>{letter * 10}</td></tr>" for letter in "abc")
            + "<tr><td>VALUE</td><td>Q</td></tr></tbody></table>"
        )
        table_text = " ".join(
            (header_a, header_b, header_c, "a" * 10, "b" * 10, "c" * 10, "VALUE", "Q")
        )

        repeated = self._table_chunks(table_text, table_html, 100, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 100, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)
        assert 'rowspan="5"' in (repeated[0].metadata.text_as_html or "")

    def and_it_does_not_degrade_a_bound_header_row_for_the_continuation_budget(self):
        header_a = "H" * 5
        header_b = "X" * 5
        header_c = "G" * 95
        table_html = (
            f'<table><tbody><tr><th rowspan="6">{header_a}</th><th>{header_b}</th></tr>'
            f"<tr><th>{header_c}</th></tr>"
            + "".join(f"<tr><td>{letter * 30}</td></tr>" for letter in "abc")
            + "<tr><td>VALUE</td><td>Q</td></tr></tbody></table>"
        )
        table_text = " ".join(
            (header_a, header_b, header_c, "a" * 30, "b" * 30, "c" * 30, "VALUE", "Q")
        )

        repeated = self._table_chunks(table_text, table_html, 200, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 200, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)

    def and_it_accounts_for_incoming_span_text_in_the_header_split_preflight(self):
        header_a = "H" * 20
        header_b = "X" * 5
        header_c = "G" * 30
        body_rows = [letter * 20 for letter in "abcd"]
        table_html = (
            f'<table><tbody><tr><th rowspan="6">{header_a}</th><th>{header_b}</th></tr>'
            f"<tr><th>{header_c}</th></tr>"
            + "".join(f"<tr><td>{text}</td></tr>" for text in body_rows)
            + "</tbody></table>"
        )
        table_text = " ".join((header_a, header_b, header_c, *body_rows))

        repeated = self._table_chunks(table_text, table_html, 100, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 100, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)
        assert all(len(c.text) <= 100 for c in repeated)

    @pytest.mark.parametrize("rowspan", ["4", "0"])
    def and_it_keeps_a_fitting_header_prefix_out_of_the_reduced_first_fragment(self, rowspan: str):
        table_html = (
            f'<table><tbody><tr><th rowspan="{rowspan}">H</th><th>{"X" * 23}</th></tr>'
            f"<tr><th>{'G' * 25}</th></tr>"
            f"<tr><td>{'a' * 30}</td></tr><tr><td>{'b' * 30}</td></tr>"
            "</tbody></table>"
        )
        table_text = " ".join(("H", "X" * 23, "G" * 25, "a" * 30, "b" * 30))

        repeated = self._table_chunks(table_text, table_html, 100, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 100, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)

    def and_it_keeps_repetition_when_a_rowspan_bound_header_group_fits_the_first_chunk(self):
        header_a = "H"
        header_b = "A" * 22
        header_c = "B" * 50
        body_rows = ["x" * 20, "y" * 20]
        chunks = self._table_chunks(
            table_text=" ".join((header_a, header_b, header_c, *body_rows)),
            table_html=(
                "<table><thead>"
                f'<tr><th rowspan="2">{header_a}</th><th>{header_b}</th></tr>'
                f"<tr><th>{header_c}</th></tr>"
                "</thead><tbody>"
                + "".join(f"<tr><td>{text}</td></tr>" for text in body_rows)
                + "</tbody></table>"
            ),
            max_characters=100,
            repeat_table_headers=True,
        )

        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 2]

    def and_it_scans_a_singleton_header_after_a_clipped_row_group_flush(self):
        header_a = "A" * 24
        header_b = "B" * 50
        body = "x" * 20
        table_html = (
            f'<table><thead><tr><th rowspan="0">{header_a}</th></tr></thead>'
            f"<tbody><tr><th>{header_b}</th></tr><tr><td>{body}</td></tr></tbody></table>"
        )
        table_text = " ".join((header_a, header_b, body))

        repeated = self._table_chunks(table_text, table_html, 100, repeat_table_headers=True)
        baseline = self._table_chunks(table_text, table_html, 100, repeat_table_headers=False)

        assert [(c.text, c.metadata.text_as_html) for c in repeated] == [
            (c.text, c.metadata.text_as_html) for c in baseline
        ]
        assert [c.metadata.num_carried_over_header_rows for c in repeated] == [0] * len(repeated)

    def it_uses_its_table_as_the_sole_chunk_when_it_fits_in_the_window(self):
        html_table = (
            "<table>\n"
            "<thead>\n"
            "<tr><th>Header Col 1 </th><th>Header Col 2 </th></tr>\n"
            "</thead>\n"
            "<tbody>\n"
            "<tr><td>Lorem ipsum  </td><td>adipiscing   </td></tr>\n"
            "</tbody>\n"
            "</table>"
        )
        text_table = "Header Col 1  Header Col 2\nLorem ipsum   adipiscing"

        chunk_iter = _TableChunker.iter_chunks(
            Table(text_table, metadata=ElementMetadata(text_as_html=html_table)),
            overlap_prefix="ctus porta volutpat.",
            opts=ChunkingOptions(max_characters=175),
        )

        chunk = next(chunk_iter)
        assert isinstance(chunk, Table)
        assert chunk.text == (
            "ctus porta volutpat.\nHeader Col 1  Header Col 2\nLorem ipsum   adipiscing"
        )
        assert chunk.metadata.text_as_html == (
            "<table>"
            "<tr><td>Header Col 1</td><td>Header Col 2</td></tr>"
            "<tr><td>Lorem ipsum</td><td>adipiscing</td></tr>"
            "</table>"
        )
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def it_drops_the_overlap_prefix_instead_of_splitting_a_table_that_fits_the_window_alone(
        self, word_token_counter_: Mock
    ):
        """Token counting: a table that fits the window on its own stays a `Table`."""
        html_table = (
            "<table><tr><td>one</td><td>two</td><td>three</td>"
            "<td>four</td><td>five</td><td>six</td></tr></table>"
        )
        table = Table(
            "one two three four five six", metadata=ElementMetadata(text_as_html=html_table)
        )
        opts = ChunkingOptions(max_tokens=8, tokenizer="cl100k_base")

        chunk_iter = _TableChunker.iter_chunks(table, overlap_prefix="alpha beta gamma", opts=opts)

        chunk = next(chunk_iter)
        assert isinstance(chunk, Table)
        assert chunk.text == "one two three four five six"
        assert chunk.metadata.text_as_html == html_table
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def but_not_when_the_table_is_oversized_on_its_own(self, word_token_counter_: Mock):
        """A table that does not fit the window on its own still takes the split path."""
        table = Table("one two three four five six seven eight nine")
        opts = ChunkingOptions(max_tokens=6, tokenizer="cl100k_base")

        chunks = list(
            _TableChunker.iter_chunks(table, overlap_prefix="alpha beta gamma", opts=opts)
        )

        assert len(chunks) > 1
        assert all(isinstance(chunk, TableChunk) for chunk in chunks)

    def but_not_when_the_table_is_is_empty_or_contains_only_whitespace(self):
        html_table = "<table><tr><td/><td>  \t  \n   </td></tr></table>"

        chunk_iter = _TableChunker.iter_chunks(
            Table("  \t  \n  ", metadata=ElementMetadata(text_as_html=html_table)),
            overlap_prefix="volutpat.",
            opts=ChunkingOptions(max_characters=175),
        )

        with pytest.raises(StopIteration):
            next(chunk_iter)

    def and_it_includes_the_original_table_element_in_metadata_when_so_instructed(self):
        table = Table("foo bar", metadata=ElementMetadata(text_as_html="<table>foo bar</table>"))
        opts = ChunkingOptions(include_orig_elements=True)

        chunk_iter = _TableChunker.iter_chunks(table, "", opts)

        chunk = next(chunk_iter)
        assert isinstance(chunk, Table)
        assert chunk.metadata.orig_elements == [table]
        assert chunk.metadata.text_as_html == "<table>foo bar</table>"
        # --
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def but_not_when_instructed_not_to(self):
        chunk_iter = _TableChunker.iter_chunks(
            Table("foobar"), "", ChunkingOptions(include_orig_elements=False)
        )

        chunk = next(chunk_iter)

        assert isinstance(chunk, Table)
        assert chunk.metadata.orig_elements is None

    def it_splits_its_table_into_TableChunks_when_the_table_text_exceeds_the_window(self):
        html_table = """\
            <table>
            <thead>
            <tr><th>Header Col 1   </th><th>Header Col 2  </th></tr>
            </thead>
            <tbody>
            <tr><td>Lorem ipsum    </td><td>A Link example</td></tr>
            <tr><td>Consectetur    </td><td>adipiscing elit</td></tr>
            <tr><td>Nunc aliquam   </td><td>id enim nec molestie</td></tr>
            </tbody>
            </table>
        """
        text_table = (
            "Header Col 1   Header Col 2\n"
            "Lorem ipsum    dolor sit amet\n"
            "Consectetur    adipiscing elit\n"
            "Nunc aliquam   id enim nec molestie\n"
            "Vivamus quis   nunc ipsum donec ac fermentum"
        )

        chunk_iter = _TableChunker.iter_chunks(
            Table(text_table, metadata=ElementMetadata(text_as_html=html_table)),
            overlap_prefix="",
            opts=ChunkingOptions(
                max_characters=100,
                text_splitting_separators=("\n", " "),
                repeat_table_headers=False,
            ),
        )

        chunk = next(chunk_iter)
        assert isinstance(chunk, TableChunk)
        assert chunk.text == (
            "Header Col 1 Header Col 2 Lorem ipsum A Link example Consectetur adipiscing elit"
        )
        assert chunk.metadata.text_as_html == (
            "<table>"
            "<tr><td>Header Col 1</td><td>Header Col 2</td></tr>"
            "<tr><td>Lorem ipsum</td><td>A Link example</td></tr>"
            "<tr><td>Consectetur</td><td>adipiscing elit</td></tr>"
            "</table>"
        )
        assert chunk.metadata.is_continuation is None
        # --
        chunk = next(chunk_iter)
        assert isinstance(chunk, TableChunk)
        assert chunk.text == "Nunc aliquam id enim nec molestie"
        assert chunk.metadata.text_as_html == (
            "<table><tr><td>Nunc aliquam</td><td>id enim nec molestie</td></tr></table>"
        )
        assert chunk.metadata.is_continuation
        # --
        with pytest.raises(StopIteration):
            next(chunk_iter)

    def and_it_includes_the_whole_original_Table_in_each_metadata_when_so_instructed(self):
        """Even though text and html are split, the orig_elements metadata is not."""
        table = Table(
            "Header Col 1   Header Col 2\nLorem ipsum   dolor sit amet",
            metadata=ElementMetadata(text_as_html="<table/>"),
        )
        opts = ChunkingOptions(max_characters=30, include_orig_elements=True)

        chunk_iter = _TableChunker.iter_chunks(table, overlap_prefix="", opts=opts)

        chunk = next(chunk_iter)
        assert isinstance(chunk, TableChunk)
        assert chunk.text == "Header Col 1   Header Col 2"
        assert chunk.metadata.orig_elements == [table]
        assert not chunk.metadata.is_continuation
        # --
        chunk = next(chunk_iter)
        assert isinstance(chunk, TableChunk)
        assert chunk.text == "Lorem ipsum   dolor sit amet"
        assert chunk.metadata.orig_elements == [table]
        assert chunk.metadata.is_continuation

    def but_it_omits_orig_elements_when_the_split_Table_is_too_large_to_repeat(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 40)
        table = Table(
            "Header Col 1   Header Col 2\nLorem ipsum   dolor sit amet",
            metadata=ElementMetadata(text_as_html="<table/>"),
        )
        opts = ChunkingOptions(max_characters=30, include_orig_elements=True)

        chunks = list(_TableChunker.iter_chunks(table, overlap_prefix="", opts=opts))

        assert len(chunks) == 2
        assert all(isinstance(chunk, TableChunk) for chunk in chunks)
        assert all(chunk.metadata.orig_elements is None for chunk in chunks)
        assert "Omitting .metadata.orig_elements" in caplog.text

    def and_it_keeps_orig_elements_when_a_large_Table_still_forms_one_chunk(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        # -- the HTML exceeds the window, so the table takes the split path, but a window under 50
        # -- characters drops the HTML and the short text forms a single chunk.
        monkeypatch.setattr(chunking_base, "SPLIT_ORIG_ELEMENTS_MAX_CHARS", 10)
        table = Table(
            "cell", metadata=ElementMetadata(text_as_html="<table><tr><td>cell</td></tr></table>")
        )
        opts = ChunkingOptions(max_characters=30, include_orig_elements=True)

        chunks = list(_TableChunker.iter_chunks(table, overlap_prefix="", opts=opts))

        assert len(chunks) == 1
        assert chunks[0].metadata.orig_elements == [table]
        assert "Omitting .metadata.orig_elements" not in caplog.text

    @pytest.mark.parametrize("repeat_table_headers", [True, False])
    def it_keeps_the_table_caption_in_the_first_chunk_when_it_splits_a_table(
        self, repeat_table_headers: bool
    ):
        rows = "".join(f"<tr><td>Test{i}</td><td>{i * 10} mg/dL</td></tr>" for i in range(12))
        html_table = (
            "<table><caption>Chemistry Panel</caption>"
            f"<thead><tr><th>Test</th><th>Value</th></tr></thead><tbody>{rows}</tbody></table>"
        )
        text_table = "Chemistry Panel Test Value " + " ".join(
            f"Test{i} {i * 10} mg/dL" for i in range(12)
        )
        opts = ChunkingOptions(max_characters=120, repeat_table_headers=repeat_table_headers)

        chunks = list(
            _TableChunker.iter_chunks(
                Table(text_table, metadata=ElementMetadata(text_as_html=html_table)),
                overlap_prefix="",
                opts=opts,
            )
        )

        assert len(chunks) > 1
        assert chunks[0].text.startswith("Chemistry Panel Test Value Test0 ")
        assert chunks[0].metadata.text_as_html.startswith(
            "<table><caption>Chemistry Panel</caption><tr>"
        )
        assert all(len(c.text) <= 120 for c in chunks)
        assert all("<caption>" not in c.metadata.text_as_html for c in chunks[1:])
        reconstructed = reconstruct_table_from_chunks(chunks)[0]
        assert reconstructed.text.split() == text_table.split()
        assert reconstructed.metadata.text_as_html.startswith(
            "<table><caption>Chemistry Panel</caption>"
        )

    @staticmethod
    def _chunk_captioned_table(
        caption: str, body_html: str, max_characters: int, repeat_table_headers: bool = False
    ) -> list[TableChunk]:
        html_table = f"<table><caption>{caption}</caption>{body_html}</table>"
        table = HtmlTable.from_html_text(html_table)
        text = table.text
        opts = ChunkingOptions(
            max_characters=max_characters, repeat_table_headers=repeat_table_headers
        )
        return list(
            _TableChunker.iter_chunks(
                Table(text, metadata=ElementMetadata(text_as_html=html_table)),
                overlap_prefix="",
                opts=opts,
            )
        )

    @pytest.mark.parametrize("caption_len", [90, 98, 99, 100, 150])
    def it_keeps_captioned_chunks_within_the_hard_limit_for_near_limit_and_oversized_captions(
        self, caption_len: int
    ):
        rows = "".join(f"<tr><td>{c}</td></tr>" for c in "abcdefghijklmnopqrstuvwxyz" * 3)

        chunks = self._chunk_captioned_table("C" * caption_len, rows, max_characters=100)

        assert all(len(c.text) <= 100 for c in chunks)
        # -- a caption that leaves room for the first row is carried, any larger one is not --
        caption_is_carried = caption_len + len(" a") <= 100
        assert chunks[0].text.startswith("C" * caption_len) is caption_is_carried
        assert ("<caption>" in chunks[0].metadata.text_as_html) is caption_is_carried
        assert reconstruct_table_from_chunks(chunks)[0].text.split()[-1] == "z"

    @pytest.mark.parametrize(
        "body_html",
        [
            # -- a single first cell far larger than the window --
            f"<tr><td>{'word ' * 200}</td></tr><tr><td>next</td></tr>",
            # -- an oversized rowspan-bound group at the start of the table --
            '<tr><td rowspan="3">' + "word " * 100 + "</td><td>a</td></tr>"
            "<tr><td>" + "b " * 60 + "</td></tr><tr><td>c</td></tr><tr><td>next</td></tr>",
        ],
    )
    def it_does_not_shrink_oversized_first_row_fragments_for_a_large_caption(self, body_html: str):
        chunks = self._chunk_captioned_table("C" * 480, body_html, max_characters=500)

        assert all(len(c.text) <= 500 for c in chunks)
        # -- the caption cannot share a chunk with any whole first row, so it is not carried and
        # -- every fragment of the oversized first row gets the full window rather than one char --
        assert all("C" * 480 not in c.text for c in chunks)
        assert len(chunks) < 10

    def it_does_not_let_a_caption_split_a_repeated_multirow_header_block(self):
        header = (
            "<thead><tr><th>Group Alpha Beta Gamma</th><th>Group Delta Epsilon</th></tr>"
            "<tr><th>Unit Name</th><th>Unit Value</th></tr></thead>"
        )
        rows = "".join(f"<tr><td>row{i}</td><td>{i}</td></tr>" for i in range(20))
        body_html = f"{header}<tbody>{rows}</tbody>"

        # -- the caption leaves room for the first header row but not the second --
        chunks = self._chunk_captioned_table(
            "X" * 50, body_html, max_characters=100, repeat_table_headers=True
        )

        assert all(len(c.text) <= 100 for c in chunks)
        assert len(chunks) > 1
        assert "<caption>" not in chunks[0].metadata.text_as_html
        [table] = reconstruct_table_from_chunks(chunks)
        html = fragment_fromstring(table.metadata.text_as_html)
        assert [tr.xpath("string()") for tr in html.xpath("./thead/tr")] == [
            "Group Alpha Beta GammaGroup Delta Epsilon",
            "Unit NameUnit Value",
        ]
        assert table.text.startswith("Group Alpha Beta Gamma Group Delta Epsilon Unit Name ")

        # -- a caption that leaves room for the whole header block is carried --
        chunks = self._chunk_captioned_table(
            "X" * 20, body_html, max_characters=100, repeat_table_headers=True
        )

        assert all(len(c.text) <= 100 for c in chunks)
        assert chunks[0].text.startswith("X" * 20 + " Group Alpha")
        [table] = reconstruct_table_from_chunks(chunks)
        html = fragment_fromstring(table.metadata.text_as_html)
        assert html.xpath("./caption/text()") == ["X" * 20]
        assert len(html.xpath("./thead/tr")) == 2

    def it_reserves_room_for_the_caption_in_the_configured_measurement_units(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        opts = ChunkingOptions(max_tokens=20, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(opts, "measure", lambda text: len(text.split()))
        rows = "".join(f"<tr><td>row{i}</td><td>{i}</td></tr>" for i in range(30))
        html_table = f"<table><caption>Quarterly Revenue Summary</caption>{rows}</table>"
        table = HtmlTable.from_html_text(html_table)
        text = table.text

        chunks = list(
            _TableChunker.iter_chunks(
                Table(text, metadata=ElementMetadata(text_as_html=html_table)),
                overlap_prefix="",
                opts=opts,
            )
        )

        assert len(chunks) > 1
        # -- the caption is 25 characters but only 3 tokens, so it fits a 20-token window --
        assert chunks[0].text.startswith("Quarterly Revenue Summary row0 0 ")
        assert "<caption>Quarterly Revenue Summary</caption>" in chunks[0].metadata.text_as_html
        assert all(len(c.text.split()) <= 20 for c in chunks)
        assert reconstruct_table_from_chunks(chunks)[0].text.split() == text.split()

    def and_it_omits_a_caption_too_large_for_the_token_window(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        opts = ChunkingOptions(max_tokens=20, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(opts, "measure", lambda text: len(text.split()))
        rows = "".join(f"<tr><td>row{i}</td><td>{i}</td></tr>" for i in range(30))
        caption = " ".join(["w"] * 18)
        html_table = f"<table><caption>{caption}</caption>{rows}</table>"
        table = HtmlTable.from_html_text(html_table)

        chunks = list(
            _TableChunker.iter_chunks(
                Table(table.text, metadata=ElementMetadata(text_as_html=html_table)),
                overlap_prefix="",
                opts=opts,
            )
        )

        # -- 18 caption tokens plus a separator leave 1 token, less than the 2-token first row --
        assert chunks[0].text.startswith("row0 0 ")
        assert all("<caption>" not in c.metadata.text_as_html for c in chunks)
        assert all(len(c.text.split()) <= 20 for c in chunks)

    @pytest.mark.parametrize(
        ("first_header_cell", "caption_is_carried"),
        [
            # -- a plain header cell: the caption fits beside the two-row header block --
            ("<th>Region</th>", True),
            # -- `rowspan="0"` clips to its own `<thead>`, so the first row group cannot be
            # -- extended into the `<tbody>` header row and the caption is not carried --
            ('<th rowspan="0">Region</th>', False),
        ],
    )
    def it_omits_the_caption_when_a_clipped_header_group_cannot_join_the_next_header_row(
        self, first_header_cell: str, caption_is_carried: bool, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level(logging.DEBUG, logger="unstructured")
        body_html = (
            f"<thead><tr>{first_header_cell}<th>Quarter</th></tr></thead>"
            "<tbody><tr><th>Sub</th><th>Units</th></tr>"
            + "".join(f"<tr><td>r{i}</td><td>{i}</td></tr>" for i in range(30))
            + "</tbody>"
        )

        chunks = self._chunk_captioned_table(
            "Sales", body_html, max_characters=100, repeat_table_headers=True
        )

        assert len(chunks) > 1
        assert all(len(c.text) <= 100 for c in chunks)
        assert chunks[0].text.startswith("Sales Region") is caption_is_carried
        assert ("<caption>Sales</caption>" in chunks[0].metadata.text_as_html) is caption_is_carried
        assert all("<caption>" not in c.metadata.text_as_html for c in chunks[1:])
        assert ("Omitting the table caption" in caplog.text) is not caption_is_carried
        [table] = reconstruct_table_from_chunks(chunks)
        assert table.text.split()[-1] == "29"

    def it_reconstructs_a_split_table_that_has_no_caption(self):
        rows = "".join(f"<tr><td>row{i}</td><td>{i}</td></tr>" for i in range(30))
        html_table = f"<table><thead><tr><th>Name</th><th>Value</th></tr></thead>{rows}</table>"
        table = HtmlTable.from_html_text(html_table)
        opts = ChunkingOptions(max_characters=60, repeat_table_headers=True)

        chunks = list(
            _TableChunker.iter_chunks(
                Table(table.text, metadata=ElementMetadata(text_as_html=html_table)),
                overlap_prefix="",
                opts=opts,
            )
        )

        assert len(chunks) > 1
        [reconstructed] = reconstruct_table_from_chunks(chunks)
        assert reconstructed.text.split() == table.text.split()
        html = fragment_fromstring(reconstructed.metadata.text_as_html)
        assert html.xpath("./caption") == []
        assert html.xpath("./thead/tr/th/text()") == ["Name", "Value"]
        assert len(html.xpath("./tr")) == 30

    def it_keeps_the_caption_of_a_captioned_table_that_needs_no_split(self):
        html_table = (
            "<table><caption>Lab Panel</caption>"
            "<tr><th>Test</th><th>Value</th></tr><tr><td>Na</td><td>140</td></tr></table>"
        )

        chunks = list(
            _TableChunker.iter_chunks(
                Table(
                    "Lab Panel Test Value Na 140", metadata=ElementMetadata(text_as_html=html_table)
                ),
                overlap_prefix="",
                opts=ChunkingOptions(max_characters=500),
            )
        )

        assert len(chunks) == 1
        assert type(chunks[0]) is Table
        assert chunks[0].text == "Lab Panel Test Value Na 140"
        assert chunks[0].metadata.text_as_html.count("<caption>Lab Panel</caption>") == 1

    @pytest.mark.parametrize("caption", ["", "   ", "\n\t "])
    def it_carries_no_caption_when_the_caption_element_is_empty(
        self, caption: str, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level(logging.DEBUG, logger="unstructured")
        rows = "".join(f"<tr><td>row{i}</td><td>{i}</td></tr>" for i in range(30))

        chunks = self._chunk_captioned_table(caption, rows, max_characters=60)

        assert len(chunks) > 1
        assert chunks[0].text.startswith("row0 0 ")
        assert all("<caption" not in c.metadata.text_as_html for c in chunks)
        assert "Omitting the table caption" not in caplog.text
        [table] = reconstruct_table_from_chunks(chunks)
        assert fragment_fromstring(table.metadata.text_as_html).xpath("./caption") == []

    @pytest.mark.parametrize(
        ("text", "overlap_prefix", "expected_value"),
        [
            (
                "In rhoncus ipsum sed lectus porta volutpat.",
                "",
                "In rhoncus ipsum sed lectus porta volutpat.",
            ),
            (
                "In rhoncus ipsum sed lectus porta volutpat.",
                "ctus porta volutpat.",
                "ctus porta volutpat.\nIn rhoncus ipsum sed lectus porta volutpat.",
            ),
        ],
    )
    def it_includes_its_overlap_prefix_in_its_text_when_present(
        self, text: str, overlap_prefix: str, expected_value: str
    ):
        table_chunker = _TableChunker(
            Table(text), overlap_prefix=overlap_prefix, opts=ChunkingOptions()
        )
        assert table_chunker._text_with_overlap == expected_value

    def it_computes_metadata_for_each_chunk_to_help(self):
        table = Table("Lorem ipsum", metadata=ElementMetadata(text_as_html="<table/>"))
        table_chunker = _TableChunker(table, overlap_prefix="", opts=ChunkingOptions())

        metadata = table_chunker._metadata

        assert metadata.text_as_html == "<table/>"
        # -- opts.include_orig_elements is True by default --
        assert metadata.orig_elements == [table]
        # -- it produces a new instance each time it is called so changing one chunk's metadata does
        # -- not change that of any other chunk.
        assert table_chunker._metadata is not metadata

    def but_it_omits_orig_elements_from_metadata_when_so_instructed(self):
        table_chunker = _TableChunker(
            Table("Lorem ipsum", metadata=ElementMetadata(text_as_html="<table/>")),
            overlap_prefix="",
            opts=ChunkingOptions(include_orig_elements=False),
        )

        assert table_chunker._metadata.orig_elements is None

    def it_computes_the_original_elements_list_to_help(self):
        table = Table(
            "Lorem ipsum",
            metadata=ElementMetadata(text_as_html="<table/>", orig_elements=[Table("Lorem Ipsum")]),
        )
        table_chunker = _TableChunker(table, overlap_prefix="", opts=ChunkingOptions())

        orig_elements = table_chunker._orig_elements

        # -- a _TableChunker always has exactly one original (Table) element --
        assert len(orig_elements) == 1
        orig_element = orig_elements[0]
        # -- each item in orig_elements is a copy of the original element so we can mutate it
        # -- without changing user's data.
        assert orig_element == table
        assert orig_element is not table
        # -- it strips any .metadata.orig_elements from each element to prevent a recursive data
        # -- structure
        assert orig_element.metadata.orig_elements is None
        # -- computation is only on first call, all chunks get exactly the same orig-elements --
        assert table_chunker._orig_elements is orig_elements

    def it_handles_table_with_none_text_without_error(self):
        """Regression test for AttributeError when Table elements have None text."""
        table = Table(None)  # Table with None text

        # Should not raise AttributeError and should produce no chunks
        chunks = list(_TableChunker.iter_chunks(table, "", ChunkingOptions()))

        assert len(chunks) == 0

    def it_handles_invalid_html_in_text_as_html_without_error(self, caplog):
        """Regression test: gracefully skip HTML-based chunking when text_as_html is not valid HTML.

        `lxml` raises `ParserError` for strings that are not valid HTML fragments (e.g. plain text
        with no tags). The chunker should log a warning and fall back to text-only chunking rather
        than raising.
        """
        table = Table(
            "Header Col 1  Header Col 2\nLorem ipsum   dolor sit amet",
            metadata=ElementMetadata(text_as_html="not valid html"),
        )

        caplog.set_level(logging.WARNING)
        # -- should not raise ParserError --
        chunks = list(_TableChunker.iter_chunks(table, "", ChunkingOptions()))

        # -- falls back to text-only: a single Table chunk with no .text_as_html --
        assert len(chunks) == 1
        chunk = chunks[0]
        assert isinstance(chunk, Table)
        assert chunk.metadata.text_as_html is None
        assert len(caplog.records) == 1
        assert caplog.records[0].message.startswith("Could not parse text_as_html")
        assert caplog.records[0].message.endswith("not valid html")

    def it_handles_html_without_table_element_in_text_as_html_without_error(self, caplog):
        """Regression test: gracefully skip HTML-based chunking when text_as_html has no <table>.

        `HtmlTable.from_html_text` raises `ValueError` when the HTML is valid but contains no
        `<table>` element. The chunker should log a warning and fall back to text-only chunking
        rather than raising.
        """
        table = Table(
            "Header Col 1  Header Col 2\nLorem ipsum   dolor sit amet",
            metadata=ElementMetadata(text_as_html="<div>no table here</div>"),
        )

        caplog.set_level(logging.WARNING)
        # -- should not raise ValueError --
        chunks = list(_TableChunker.iter_chunks(table, "", ChunkingOptions()))

        # -- falls back to text-only: a single Table chunk with no .text_as_html --
        assert len(chunks) == 1
        chunk = chunks[0]
        assert isinstance(chunk, Table)
        assert chunk.metadata.text_as_html is None
        assert len(caplog.records) == 1
        assert caplog.records[0].message.startswith("Could not parse text_as_html")
        assert "<div>no table here</div>" in caplog.records[0].message

    def it_can_reconstruct_tables_from_a_mixed_element_list(self):
        """reconstruct_table_from_chunks recovers original tables from mixed chunked output.

        Verifies both text and HTML reconstruction, with two tables and non-table elements
        interspersed.
        """
        opts = ChunkingOptions(max_characters=75, text_splitting_separators=("\n", " "))

        # -- chunk two HTML tables, each with distinct metadata --
        chunks_1 = list(
            _TableChunker.iter_chunks(
                Table(
                    self.TEXT_TABLE_1,
                    metadata=ElementMetadata(
                        text_as_html=self.HTML_TABLE_1,
                        filename="doc1.pdf",
                        page_number=1,
                    ),
                ),
                overlap_prefix="",
                opts=opts,
            )
        )
        assert len(chunks_1) >= 2

        chunks_2 = list(
            _TableChunker.iter_chunks(
                Table(
                    self.TEXT_TABLE_2,
                    metadata=ElementMetadata(
                        text_as_html=self.HTML_TABLE_2,
                        filename="doc1.pdf",
                        page_number=3,
                    ),
                ),
                overlap_prefix="",
                opts=opts,
            )
        )
        assert len(chunks_2) >= 2

        elements: list[Element] = [
            CompositeElement(text="Preamble."),
            *chunks_1,
            CompositeElement(text="Interlude."),
            *chunks_2,
            CompositeElement(text="Epilogue."),
        ]

        # -- reconstruct tables from the mixed element list --
        tables = reconstruct_table_from_chunks(elements)

        assert len(tables) == 2
        for table in tables:
            assert isinstance(table, Table)
            assert not isinstance(table, TableChunk)

        # -- reconstructed text has same words in same order as original --
        assert tables[0].text.split() == self.TEXT_TABLE_1.split()
        assert tables[1].text.split() == self.TEXT_TABLE_2.split()

        # -- reconstructed HTML has same rows and cells in same order as original --
        for table, orig_html in zip(tables, [self.HTML_TABLE_1, self.HTML_TABLE_2]):
            assert table.metadata.text_as_html is not None
            reconstructed = fragment_fromstring(table.metadata.text_as_html)
            original = fragment_fromstring(orig_html)
            # -- same number of rows --
            assert len(reconstructed.findall(".//tr")) == len(original.findall(".//tr"))
            # -- same cells in same order --
            reconstructed_cells = [
                td.text_content().strip() for td in reconstructed.iter("td", "th")
            ]
            original_cells = [td.text_content().strip() for td in original.iter("td", "th")]
            assert reconstructed_cells == original_cells

        # -- metadata is preserved from original table --
        assert tables[0].metadata.filename == "doc1.pdf"
        assert tables[0].metadata.page_number == 1
        assert tables[1].metadata.filename == "doc1.pdf"
        assert tables[1].metadata.page_number == 3

    def it_reconstructs_repeated_header_tables_without_duplication_using_chunk_metadata(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 2, 2, 2]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text.split() == table_text.split()
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == [
            "Header A Header B",
            "Subhead A Subhead B",
            "Body 1 Alpha",
            "Body 2 Bravo",
            "Body 3 Charlie",
            "Body 4 Delta",
        ]

    def and_it_reconstructs_a_single_canonical_thead_for_carried_headers(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>Header A</th><th>Header B</th></tr>"
            "<tr><th>Subhead A</th><th>Subhead B</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha</td></tr>"
            "<tr><td>Body 2</td><td>Bravo</td></tr>"
            "<tr><td>Body 3</td><td>Charlie</td></tr>"
            "<tr><td>Body 4</td><td>Delta</td></tr>"
            "</tbody>"
            "</table>"
        )
        table_text = (
            "Header A Header B\n"
            "Subhead A Subhead B\n"
            "Body 1 Alpha\n"
            "Body 2 Bravo\n"
            "Body 3 Charlie\n"
            "Body 4 Delta"
        )

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )
        [table] = reconstruct_table_from_chunks(chunks)

        assert table.metadata.text_as_html is not None
        reconstructed = fragment_fromstring(table.metadata.text_as_html)

        assert reconstructed.xpath("./thead/tr[1]/th/text()") == ["Header A", "Header B"]
        assert reconstructed.xpath("./thead/tr[2]/th/text()") == ["Subhead A", "Subhead B"]
        assert len(reconstructed.xpath("./thead")) == 1
        assert reconstructed.xpath("./tr[1]/td/text()") == ["Body 1", "Alpha"]
        assert reconstructed.xpath("./tr[1]/th") == []

    def and_it_preserves_original_header_span_geometry_when_reconstructing_wrapped_text(self):
        table_html = (
            "<table><tbody>"
            '<tr><th rowspan="3">foo <br/>bar</th><th>Quarter</th></tr>'
            "<tr><td>Northwest Territory</td><td>Q1</td></tr>"
            "<tr><td>Southwest Territory</td><td>Q2</td></tr>"
            "<tr><td>Midwest Territory</td><td>Q3</td></tr>"
            "</tbody></table>"
        )
        chunks = self._table_chunks(
            "foo bar Quarter Northwest Territory Q1 Southwest Territory Q2 Midwest Territory Q3",
            table_html,
            80,
            repeat_table_headers=True,
        )

        [table] = reconstruct_table_from_chunks(chunks)
        reconstructed = fragment_fromstring(table.metadata.text_as_html or "")

        assert table.text.count("foo bar") == 1
        assert reconstructed.xpath("./thead/tr[1]/th[1]/@rowspan") == ["3"]

    def and_it_preserves_header_attributes_in_reconstructed_canonical_thead(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th scope='col' abbr='region-code'>Region</th>"
            "<th id='sales-group' colspan='2'>Sales</th></tr>"
            "<tr><th headers='sales-group'>Quarter</th>"
            "<th rowspan='2'>Revenue</th><th>Units</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest Territory</td><td>1200</td><td>17</td></tr>"
            "<tr><td>Southwest Territory</td><td>1400</td><td>19</td></tr>"
            "<tr><td>Midwest Territory</td><td>1600</td><td>21</td></tr>"
            "</tbody>"
            "</table>"
        )
        expected_rows = [
            "Region Sales",
            "Quarter Revenue Units",
            "Northwest Territory 1200 17",
            "Southwest Territory 1400 19",
            "Midwest Territory 1600 21",
        ]
        table_text = "\n".join(expected_rows)

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=70,
            repeat_table_headers=True,
        )
        assert len(chunks) >= 2

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.metadata.text_as_html is not None
        reconstructed = fragment_fromstring(table.metadata.text_as_html)

        assert len(reconstructed.xpath("./thead")) == 1
        assert len(reconstructed.xpath("./thead/tr")) == 2
        assert reconstructed.xpath("./thead/tr[1]/th[1]/@scope") == ["col"]
        assert reconstructed.xpath("./thead/tr[1]/th[1]/@abbr") == ["region-code"]
        assert reconstructed.xpath("./thead/tr[1]/th[2]/@colspan") == ["2"]
        assert reconstructed.xpath("./thead/tr[2]/th[1]/@headers") == ["sales-group"]
        # -- Reconstruction restores the original header geometry, so Revenue again reaches the
        # -- original Northwest row rather than retaining the continuation copy's clipped span. --
        assert reconstructed.xpath("./thead/tr[2]/th[2]/@rowspan") == ["2"]
        assert reconstructed.xpath("./tr[1]/th") == []
        assert self._row_texts(table.metadata.text_as_html) == expected_rows

    def and_it_only_builds_a_canonical_thead_when_carried_rows_match_chunk_zero_prefix(self):
        table_id = "table-with-mismatched-carried-headers"
        chunks: list[TableChunk] = [
            TableChunk(
                text="Header A Body 1",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=0,
                    num_carried_over_header_rows=0,
                    text_as_html=(
                        "<table><tr><th>Header A</th></tr><tr><td>Body 1</td></tr></table>"
                    ),
                ),
            ),
            TableChunk(
                text="Header A Header B Body 2",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=1,
                    num_carried_over_header_rows=2,
                    text_as_html=(
                        "<table>"
                        "<thead><tr><th>Header A</th></tr><tr><th>Header B</th></tr></thead>"
                        "<tr><td>Body 2</td></tr>"
                        "</table>"
                    ),
                ),
            ),
        ]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text == "Header A Body 1 Body 2"
        assert table.metadata.text_as_html is not None
        reconstructed = fragment_fromstring(table.metadata.text_as_html)
        assert reconstructed.xpath("./thead") == []
        assert self._row_texts(table.metadata.text_as_html) == ["Header A", "Body 1", "Body 2"]

    def and_it_handles_nested_markup_in_carried_header_rows_during_reconstruction(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>ID</th><th><a href='#'>Category Link</a></th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>1</td><td>Alpha data value here</td></tr>"
            "<tr><td>2</td><td>Bravo data value here</td></tr>"
            "<tr><td>3</td><td>Charlie data value here</td></tr>"
            "<tr><td>4</td><td>Delta data value here</td></tr>"
            "<tr><td>5</td><td>Echo data value here</td></tr>"
            "</tbody>"
            "</table>"
        )
        expected_row_texts = [
            "ID Category Link",
            "1 Alpha data value here",
            "2 Bravo data value here",
            "3 Charlie data value here",
            "4 Delta data value here",
            "5 Echo data value here",
        ]
        expected_text = " ".join(expected_row_texts)

        chunks = self._table_chunks(
            table_text="placeholder",
            table_html=table_html,
            max_characters=80,
            repeat_table_headers=True,
        )
        assert len(chunks) >= 2
        assert chunks[0].metadata.num_carried_over_header_rows == 0
        assert [c.metadata.num_carried_over_header_rows for c in chunks[1:]] == [1] * (
            len(chunks) - 1
        )
        for chunk in chunks[1:]:
            assert chunk.text.startswith("ID Category Link ")

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text.split() == expected_text.split()
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == expected_row_texts

    def and_it_does_not_synthesize_carried_header_rows_for_no_header_tables(self):
        table_html = (
            "<table>"
            "<tbody>"
            "<tr><td>Body 1</td><td>Alpha value</td></tr>"
            "<tr><td>Body 2</td><td>Bravo value</td></tr>"
            "<tr><td>Body 3</td><td>Charlie value</td></tr>"
            "</tbody>"
            "</table>"
        )
        expected_rows = [
            "Body 1 Alpha value",
            "Body 2 Bravo value",
            "Body 3 Charlie value",
        ]
        table_text = "\n".join(expected_rows)

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        assert len(chunks) == 2
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 0]
        assert all("<thead>" not in (c.metadata.text_as_html or "") for c in chunks)

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text.split() == table_text.split()
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == expected_rows

    def and_it_keeps_single_chunk_tables_out_of_table_chunk_reconstruction(self):
        table_html = (
            "<table>"
            "<thead><tr><th>Col A</th><th>Col B</th></tr></thead>"
            "<tbody><tr><td>Only body row</td><td>42</td></tr></tbody>"
            "</table>"
        )
        table_text = "Col A Col B\nOnly body row 42"

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=500,
            repeat_table_headers=True,
        )

        assert len(chunks) == 1
        [single_chunk_table] = chunks
        assert isinstance(single_chunk_table, Table)
        assert not isinstance(single_chunk_table, TableChunk)
        assert single_chunk_table.metadata.table_id is None
        assert single_chunk_table.metadata.chunk_index is None
        assert single_chunk_table.metadata.num_carried_over_header_rows is None

        assert (
            reconstruct_table_from_chunks([Text("Preamble"), single_chunk_table, Text("Epilogue")])
            == []
        )

    def and_it_reconstructs_three_header_row_tables_without_duplication(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th>H1</th><th>H2</th></tr>"
            "<tr><th>SubA</th><th>SubB</th></tr>"
            "<tr><th>Units</th><th>USD</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>Northwest Territory</td><td>100 units</td></tr>"
            "<tr><td>Southwest Territory</td><td>200 units</td></tr>"
            "<tr><td>Midwest Territory</td><td>300 units</td></tr>"
            "</tbody>"
            "</table>"
        )
        expected_rows = [
            "H1 H2",
            "SubA SubB",
            "Units USD",
            "Northwest Territory 100 units",
            "Southwest Territory 200 units",
            "Midwest Territory 300 units",
        ]
        table_text = "\n".join(expected_rows)

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=55,
            repeat_table_headers=True,
        )

        assert len(chunks) == 3
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 3, 3]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text.split() == table_text.split()
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == expected_rows

    def and_it_reconstructs_mixed_section_markup_in_row_order(self):
        table_html = (
            "<table>"
            "<thead>"
            "<tr><th><section><span>Main Header</span></section></th><th>Value</th></tr>"
            "<tr><th>Subhead</th><th><section>Units</section></th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td><section>North Region</section></td><td>10 widgets</td></tr>"
            "<tr><td>South Region</td><td>20 widgets</td></tr>"
            "</tbody>"
            "<tfoot>"
            "<tr><td>Total</td><td>30 widgets</td></tr>"
            "</tfoot>"
            "</table>"
        )
        expected_rows = [
            "Main Header Value",
            "Subhead Units",
            "North Region 10 widgets",
            "South Region 20 widgets",
            "Total 30 widgets",
        ]
        table_text = "\n".join(expected_rows)

        chunks = self._table_chunks(
            table_text=table_text,
            table_html=table_html,
            max_characters=70,
            repeat_table_headers=True,
        )

        assert len(chunks) == 3
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 2, 2]
        for chunk in chunks[1:]:
            assert chunk.metadata.text_as_html is not None
            continuation_table = fragment_fromstring(chunk.metadata.text_as_html)
            assert continuation_table.xpath("./thead/tr[1]/th[1]/section/span/text()") == [
                "Main Header"
            ]
            assert continuation_table.xpath("./thead/tr[2]/th[2]/section/text()") == ["Units"]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text.split() == table_text.split()
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == expected_rows

    def it_treats_missing_carried_header_row_counts_as_zero_during_reconstruction(self):
        """Missing carried-header metadata defaults to no carried rows during reconstruction."""
        table_id = "table-with-missing-header-count"
        chunks: list[Element] = [
            TableChunk(
                text="Header Body 1",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=0,
                    num_carried_over_header_rows=0,
                    text_as_html="<table><tr><td>Header</td></tr><tr><td>Body 1</td></tr></table>",
                ),
            ),
            TableChunk(
                text="Header Body 2",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=1,
                    num_carried_over_header_rows=None,
                    text_as_html="<table><tr><td>Header</td></tr><tr><td>Body 2</td></tr></table>",
                ),
            ),
        ]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.text == "Header Body 1 Header Body 2"
        assert table.metadata.text_as_html is not None
        assert self._row_texts(table.metadata.text_as_html) == [
            "Header",
            "Body 1",
            "Header",
            "Body 2",
        ]

    def it_orders_chunks_with_missing_chunk_index_after_numbered_chunks(self):
        """Chunks missing `chunk_index` are merged after indexed chunks for stable ordering."""
        table_id = "table-with-missing-index"
        elements: list[Element] = [
            TableChunk(
                text="third",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=None,
                    text_as_html="<table><tr><td>third</td></tr></table>",
                ),
            ),
            TableChunk(
                text="second",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=1,
                    text_as_html="<table><tr><td>second</td></tr></table>",
                ),
            ),
            TableChunk(
                text="first",
                metadata=ElementMetadata(
                    table_id=table_id,
                    chunk_index=0,
                    text_as_html="<table><tr><td>first</td></tr></table>",
                ),
            ),
        ]

        table = reconstruct_table_from_chunks(elements)[0]
        assert table.text == "first second third"

        reconstructed = fragment_fromstring(table.metadata.text_as_html)
        assert [cell.text_content().strip() for cell in reconstructed.iter("td")] == [
            "first",
            "second",
            "third",
        ]

    def it_sets_chunk_sequencing_metadata_on_table_chunks(self):
        """Split table chunks carry table_id and chunk_index for reconstruction."""
        opts = ChunkingOptions(max_characters=75, text_splitting_separators=("\n", " "))

        chunks = list(
            _TableChunker.iter_chunks(
                Table(
                    self.TEXT_TABLE_1,
                    metadata=ElementMetadata(text_as_html=self.HTML_TABLE_1),
                ),
                overlap_prefix="",
                opts=opts,
            )
        )

        assert len(chunks) >= 2
        # -- all chunks share the same table_id --
        table_ids = {c.metadata.table_id for c in chunks}
        assert len(table_ids) == 1
        assert None not in table_ids
        # -- chunk_index is sequential starting from 0 --
        assert [c.metadata.chunk_index for c in chunks] == list(range(len(chunks)))
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0] * len(chunks)

    def it_does_not_set_chunk_sequencing_metadata_on_unsplit_table(self):
        """A table that fits in one chunk has no table_id or chunk_index."""
        chunks = list(
            _TableChunker.iter_chunks(
                Table("short", metadata=ElementMetadata(text_as_html="<table>short</table>")),
                overlap_prefix="",
                opts=ChunkingOptions(max_characters=500),
            )
        )

        assert len(chunks) == 1
        assert isinstance(chunks[0], Table)
        assert chunks[0].metadata.table_id is None
        assert chunks[0].metadata.chunk_index is None

    def it_preserves_nested_table_structure_when_reconstructing_html(self):
        """Only top-level rows should be merged; nested table rows must stay nested."""
        nested_html = "<table><tr><td><table><tr><td>Nested</td></tr></table></td></tr></table>"

        chunks: list[Element] = [
            TableChunk(
                "Nested",
                metadata=ElementMetadata(
                    text_as_html=nested_html,
                    table_id="nested-table",
                    chunk_index=0,
                ),
            )
        ]

        [table] = reconstruct_table_from_chunks(chunks)

        assert table.metadata.text_as_html is not None
        reconstructed = fragment_fromstring(table.metadata.text_as_html)
        assert len(reconstructed.xpath("./tr")) == 1
        assert len(reconstructed.xpath("./tr/td/table/tr")) == 1
        assert reconstructed.xpath("string(./tr/td/table/tr/td)").strip() == "Nested"


# ================================================================================================
# HTML SPLITTERS
# ================================================================================================


class Describe_HtmlTableSplitter:
    """Unit-test suite for `unstructured.chunking.base._HtmlTableSplitter`."""

    def it_makes_progress_when_a_token_splitter_cannot_consume_the_next_code_point(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        html_table = HtmlTable.from_html_text("<table><tr><td>a🫠z</td></tr></table>")
        splitter = _HtmlTableSplitter(
            html_table, ChunkingOptions(max_tokens=12, tokenizer="cl100k_base")
        )
        cell = next(next(html_table.iter_rows()).iter_cells())

        def fake_split(_self: _TextSplitter, text: str) -> tuple[str, str]:
            return {
                "a🫠z": ("a", "🫠z"),
                "🫠z": ("", "🫠z"),
                "z": ("z", ""),
            }[text]

        monkeypatch.setattr(_TextSplitter, "__call__", fake_split)

        splits = list(splitter._iter_cell_splits(cell, maxlen=12))

        assert [text for text, _html in splits] == ["a", "🫠", "z"]

    def it_disables_repeated_headers_that_force_one_code_point_token_fragments(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        html_table = HtmlTable.from_html_text(
            "<table><tr><th>1234567</th></tr><tr><td>🫠🫠🫠🫠🫠</td></tr></table>"
        )
        opts = ChunkingOptions(max_tokens=20, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(
            ChunkingOptions,
            "measure",
            lambda _self, text: sum(3 if char == "🫠" else 1 for char in text),
        )

        splitter = _HtmlTableSplitter(html_table, opts, header_row_count=1)

        assert splitter._would_starve_oversized_body_cell is True
        assert splitter.carried_over_header_row_count == 0

    def it_only_measures_the_header_prefix_when_materializing_incoming_spans(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        n_body_rows = 100
        html_table = HtmlTable.from_html_text(
            f'<table><tr><th rowspan="{n_body_rows + 2}">H</th></tr>'
            "<tr><th>S</th></tr>"
            + "".join(
                f'<tr><td rowspan="{n_body_rows - idx}">{"A" * 95}</td></tr>'
                for idx in range(n_body_rows)
            )
            + "</table>"
        )
        measured_texts: list[str] = []

        def measure(_self: ChunkingOptions, text: str) -> int:
            measured_texts.append(text)
            return len(text)

        monkeypatch.setattr(ChunkingOptions, "measure", measure)
        splitter = _HtmlTableSplitter(
            html_table, ChunkingOptions(max_characters=500), header_row_count=2
        )

        assert splitter._materialized_row_text_lens == (1, 3)
        assert measured_texts == ["H", "H S"]

    def it_splits_an_HTML_table_on_whole_row_boundaries_when_possible(self):
        opts = ChunkingOptions(max_characters=(40))
        html_table = HtmlTable.from_html_text(
            """
            <table border="1" class="dataframe">
              <tbody>
                <tr>
                  <td>Stanley
              Cups</td>
                  <td></td>
                  <td></td>
                </tr>
                <tr>
                  <td>Team</td>
                  <td>Location</td>
                  <td>Stanley Cups</td>
                </tr>
                <tr>
                  <td>Blues</td>
                  <td>STL</td>
                  <td>1</td>
                </tr>
                <tr>
                  <td>Flyers</td>
                  <td>PHI</td>
                  <td>2</td>
                </tr>
                <tr>
                  <td>Maple Leafs</td>
                  <td>TOR</td>
                  <td>13</td>
                </tr>
              </tbody>
            </table>
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "Stanley Cups Team Location Stanley Cups",
                "<table>"
                "<tr><td>Stanley Cups</td><td/><td/></tr>"
                "<tr><td>Team</td><td>Location</td><td>Stanley Cups</td></tr>"
                "</table>",
            ),
            (
                "Blues STL 1 Flyers PHI 2",
                "<table>"
                "<tr><td>Blues</td><td>STL</td><td>1</td></tr>"
                "<tr><td>Flyers</td><td>PHI</td><td>2</td></tr>"
                "</table>",
            ),
            (
                "Maple Leafs TOR 13",
                "<table><tr><td>Maple Leafs</td><td>TOR</td><td>13</td></tr></table>",
            ),
        ]

    def and_it_splits_an_oversized_row_on_an_even_cell_boundary_when_possible(self):
        opts = ChunkingOptions(max_characters=(93))
        html_table = HtmlTable.from_html_text(
            """
            <html><body><table>
              <tr>
                <td>Lorem ipsum dolor sit amet.</td>
                <td>   Consectetur    adipiscing     elit.   </td>
                <td>
                  Laboris nisi ut
                  aliquip ex ea commodo.
                </td>
              </tr>
              <tr>
                <td>Duis</td>
                <td>Dolor</td>
              </tr>
              <tr>
                <td>Duis</td>
                <td>Cillum</td>
              </tr>
            </table></body></html>
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "Lorem ipsum dolor sit amet. Consectetur adipiscing elit.",
                "<table><tr>"
                "<td>Lorem ipsum dolor sit amet.</td>"
                "<td>Consectetur adipiscing elit.</td>"
                "</tr></table>",
            ),
            (
                "Laboris nisi ut aliquip ex ea commodo.",
                "<table><tr><td>Laboris nisi ut aliquip ex ea commodo.</td></tr></table>",
            ),
            (
                "Duis Dolor Duis Cillum",
                "<table>"
                "<tr><td>Duis</td><td>Dolor</td></tr>"
                "<tr><td>Duis</td><td>Cillum</td></tr>"
                "</table>",
            ),
        ]

    def but_it_does_not_emit_a_subtable_of_only_empty_cells_or_rows(self):
        opts = ChunkingOptions(max_characters=80)
        html_table = HtmlTable.from_html_text(
            "<table>"
            f"<tr><td/><td/><td>{'Lorem ipsum dolor sit amet. ' * 3}</td></tr>"
            "<tr><td/></tr><tr><td/></tr>"
            "</table>"
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "Lorem ipsum dolor sit amet. Lorem ipsum dolor",
                "<table><tr><td>Lorem ipsum dolor sit amet. Lorem ipsum dolor</td></tr></table>",
            ),
            (
                "sit amet. Lorem ipsum dolor sit amet.",
                "<table><tr><td>sit amet. Lorem ipsum dolor sit amet.</td></tr></table>",
            ),
        ]

    def and_it_splits_an_oversized_cell_on_an_even_word_boundary(self):
        opts = ChunkingOptions(max_characters=(100))
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <thead>
                <tr>
                  <td>
                    Lorem ipsum dolor sit amet,
                    consectetur adipiscing elit.
                    Sed do eiusmod tempor
                    incididunt ut labore et dolore magna aliqua.
                  </td>
                  <td> Ut enim ad minim veniam.           </td>
                  <td> Quis nostrud exercitation ullamco. </td>
                </tr>
              </thead>
              <tbody>
                <tr><td>Duis aute irure dolor</td></tr>
                <tr><td>In reprehenderit voluptate.</td></tr>
              </tbody>
            </table
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "Lorem ipsum dolor sit amet, consectetur adipiscing elit. Sed do",
                "<table>"
                "<tr><td>Lorem ipsum dolor sit amet, consectetur adipiscing elit. Sed do</td></tr>"
                "</table>",
            ),
            (
                "eiusmod tempor incididunt ut labore et dolore magna aliqua.",
                "<table>"
                "<tr><td>eiusmod tempor incididunt ut labore et dolore magna aliqua.</td></tr>"
                "</table>",
            ),
            (
                "Ut enim ad minim veniam. Quis nostrud exercitation ullamco.",
                "<table><tr>"
                "<td>Ut enim ad minim veniam.</td>"
                "<td>Quis nostrud exercitation ullamco.</td>"
                "</tr></table>",
            ),
            (
                "Duis aute irure dolor In reprehenderit voluptate.",
                "<table>"
                "<tr><td>Duis aute irure dolor</td></tr>"
                "<tr><td>In reprehenderit voluptate.</td></tr>"
                "</table>",
            ),
        ]

    def and_it_preserves_colspan_when_splitting_an_oversized_cell(self):
        opts = ChunkingOptions(max_characters=50)
        words = " ".join(["word"] * 30)
        html_table = HtmlTable.from_html_text(
            f'<table><tr><td colspan="2">{words}</td></tr></table>'
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) > 1
        for _, html in chunks:
            assert html.startswith('<table><tr><td colspan="2">')
            assert len(html) <= 50

    def and_it_accounts_for_a_large_colspan_attributes_own_overhead_when_splitting(self):
        """A `colspan` attribute is real characters ("` colspan="100""), on top of the plain
        `<td></td>` overhead a fixed constant would assume -- a cell with a large `colspan` must
        reserve more room for it, not just for the text content."""
        opts = ChunkingOptions(max_characters=50)
        words = " ".join(["word"] * 30)
        html_table = HtmlTable.from_html_text(
            f'<table><tr><td colspan="100">{words}</td></tr></table>'
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) > 1
        for _, html in chunks:
            assert html.startswith('<table><tr><td colspan="100">')
            assert len(html) <= 50

    def and_it_accounts_for_html_escaping_when_splitting_an_oversized_cell(self):
        """Cell text is HTML-escaped (`&` -> `&amp;`, etc.) when formatted, which can make the
        formatted fragment longer than the raw text a word-boundary split was budgeted for."""
        opts = ChunkingOptions(max_characters=50)
        text = " & ".join(["x"] * 20)
        html_table = HtmlTable.from_html_text(f"<table><tr><td>{text}</td></tr></table>")

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) > 1
        for _, html in chunks:
            assert len(html) <= 50
        # -- no text lost or duplicated across the split --
        assert " ".join(text for text, _ in chunks).replace(" & ", " ").split() == ["x"] * 20
        # -- the escape itself actually landed in the emitted HTML, not just the parallel text --
        assert any("&amp;" in html for _, html in chunks)

    def and_it_accounts_for_colspan_and_escaping_together_when_splitting_an_oversized_cell(self):
        """A large `colspan` and heavy escaping both eat into a cell's usable content budget at
        once -- neither can be handled in isolation from the other."""
        opts = ChunkingOptions(max_characters=80)
        text = " & ".join(["word"] * 20)
        html_table = HtmlTable.from_html_text(
            f'<table><tr><td colspan="20">{text}</td></tr></table>'
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) > 1
        for _, html in chunks:
            assert html.startswith('<table><tr><td colspan="20">')
            assert len(html) <= 80

    def and_it_uses_the_configured_measurement_units_for_row_fitting(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        opts = ChunkingOptions(max_characters=3)
        monkeypatch.setattr(opts, "measure", lambda text: len(text.split()))
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td>supercalifragilisticexpialidocious</td></tr>
              <tr><td>pneumonoultramicroscopicsilicovolcanoconiosis</td></tr>
            </table>
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "supercalifragilisticexpialidocious pneumonoultramicroscopicsilicovolcanoconiosis",
                "<table>"
                "<tr><td>supercalifragilisticexpialidocious</td></tr>"
                "<tr><td>pneumonoultramicroscopicsilicovolcanoconiosis</td></tr>"
                "</table>",
            ),
        ]

    def and_it_splits_an_oversized_rowspan_bound_group_instead_of_emitting_it_whole(self):
        """A rowspan-bound group too big to fit even an empty chunking window is split on a row
        boundary, like an ordinary oversized row, rather than emitted whole in violation of
        `max_characters`. The covering cell's `rowspan` is rewritten in the first fragment to the
        rows it actually contains there, and re-materialized -- with its own rewritten `rowspan`
        -- in the next fragment, which doesn't include the row that originally declared it."""
        pd = pytest.importorskip("pandas")
        opts = ChunkingOptions(max_characters=50)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td rowspan="3">AAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>
              <tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>
              <tr><td>zzzzzzzzzzzzzzzzzzzz</td></tr>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            (
                "AAAAA xxxxxxxxxxxxxxxxxxxx yyyyyyyyyyyyyyyyyyyy",
                "<table>"
                '<tr><td rowspan="2">AAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>'
                "<tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>"
                "</table>",
            ),
            (
                "AAAAA zzzzzzzzzzzzzzzzzzzz",
                "<table><tr><td>AAAAA</td><td>zzzzzzzzzzzzzzzzzzzz</td></tr></table>",
            ),
        ]
        for text, _ in chunks:
            assert len(text) <= 50
        for _, html in chunks:
            grid = pd.read_html(io.StringIO(html))[0].to_numpy().tolist()
            for row in grid:
                assert row[0] == "AAAAA"

    def and_it_splits_a_hallucinated_rowspan_that_reaches_the_tables_last_row(self):
        """A model/OCR-hallucinated `rowspan` (e.g. "20" on a cell whose real span is more like
        2-3 rows) is bound by finding-1's fix to its true reach -- the table's last row -- rather
        than to its own row-group, so the resulting group is now realistically bigger than
        before. When that bigger group doesn't fit even an empty chunking window, splitting it
        must still honor `max_characters`/`max_tokens`, not fall back to emitting it whole."""
        pd = pytest.importorskip("pandas")
        opts = ChunkingOptions(max_characters=60)
        body_rows = "".join(
            f"<tr><td>row{i} extra padding text here</td></tr>" for i in range(1, 8)
        )
        html_table = HtmlTable.from_html_text(
            f"""
            <table>
              <tr>
                <td rowspan="20">covering cell text here padding</td>
                <td>row0 extra padding</td>
              </tr>
              {body_rows}
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        # (a) every emitted chunk is at or below `max_characters` --
        for text, _ in chunks:
            assert len(text) <= 60
        # (b) every emitted chunk is well-formed, parseable HTML, and (d) each fragment's
        # -- rewritten `rowspan` reflects only the rows actually present in that fragment --
        # -- (a fragment with N rows never declares a covering `rowspan` bigger than N) --
        for _, html in chunks:
            reparsed = HtmlTable.from_html_text(html)
            rows = list(reparsed.iter_rows())
            assert rows, f"chunk has no rows: {html}"
            for idx, row in enumerate(rows):
                if row.max_rowspan is not None:
                    assert idx + row.max_rowspan - 1 < len(rows)
        # -- the covering cell's own text correctly lands in every row it claims to cover --
        for _, html in chunks:
            grid = pd.read_html(io.StringIO(html))[0].to_numpy().tolist()
            for row in grid:
                assert row[0] == "covering cell text here padding"
        # (c) no cell text is silently dropped across the full set of fragments -- every row's
        # -- own (non-covering) text appears exactly once --
        combined_text = " ".join(text for text, _ in chunks)
        for i in range(1, 8):
            assert combined_text.count(f"row{i} extra padding text here") == 1
        assert combined_text.count("row0 extra padding") == 1

    def and_it_keeps_a_fully_consumed_continuation_row_with_its_rowspan_origin(self):
        """The empty `<tr>` a fully-consumed continuation row emits (so a `rowspan` still counts
        actual `<tr>` elements) must never be separated from the row whose `rowspan` covers it,
        and a later, independent row may still join the same chunk when there's room."""
        opts = ChunkingOptions(max_characters=70)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td colspan="2" rowspan="2">BIGMERGEBIGMERGEBIGMERGE</td></tr>
              <tr></tr>
              <tr><td>pppppppppppppppppppp</td><td>qqqqqqqqqqqqqqqqqqqq</td></tr>
              <tr><td>rrrrrrrrrrrrrrrrrrrr</td><td>ssssssssssssssssssss</td></tr>
              <tr><td>tttttttttttttttttttt</td><td>uuuuuuuuuuuuuuuuuuuu</td></tr>
            </table>
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "BIGMERGEBIGMERGEBIGMERGE pppppppppppppppppppp qqqqqqqqqqqqqqqqqqqq",
                "<table>"
                '<tr><td colspan="2" rowspan="2">BIGMERGEBIGMERGEBIGMERGE</td></tr>'
                "<tr/>"
                "<tr><td>pppppppppppppppppppp</td><td>qqqqqqqqqqqqqqqqqqqq</td></tr>"
                "</table>",
            ),
            (
                "rrrrrrrrrrrrrrrrrrrr ssssssssssssssssssss",
                "<table><tr><td>rrrrrrrrrrrrrrrrrrrr</td><td>ssssssssssssssssssss</td></tr></table>",
            ),
            (
                "tttttttttttttttttttt uuuuuuuuuuuuuuuuuuuu",
                "<table><tr><td>tttttttttttttttttttt</td><td>uuuuuuuuuuuuuuuuuuuu</td></tr></table>",
            ),
        ]

    def and_it_does_not_drop_a_rowspan_that_reaches_past_the_last_row(self):
        """A malformed but browser-tolerated `rowspan` naming more rows than the table has must
        still yield its rows, not disappear because the group-closing index it names is never
        reached -- and, since the group is too big to fit even an empty chunking window here,
        each fragment's `rowspan` is rewritten to only the rows it actually contains, with the
        covering cell's text re-materialized into the fragment that doesn't include the row that
        originally declared it."""
        opts = ChunkingOptions(max_characters=25)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td rowspan="3">A</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>
              <tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            (
                "A xxxxxxxxxxxxxxxxxxxx",
                "<table><tr><td>A</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr></table>",
            ),
            (
                "A yyyyyyyyyyyyyyyyyyyy",
                "<table><tr><td>A</td><td>yyyyyyyyyyyyyyyyyyyy</td></tr></table>",
            ),
        ]
        for text, _ in chunks:
            assert len(text) <= 25

    def and_it_treats_rowspan_0_as_spanning_every_remaining_row(self):
        """`rowspan="0"` is HTML's spelling for "spans every remaining row in the row group" —
        the largest possible span, not the absence of one. This model doesn't track
        `<thead>`/`<tbody>`/`<tfoot>` boundaries here (no explicit sections), so it resolves to
        the rest of the table, binding both rows into one rowspan-bound group. The window here is
        too small even for the first row's own cells, so the group degrades all the way to
        cell-level splitting -- the same tolerance already granted a single oversized cell --
        rather than being emitted whole in violation of `max_characters`."""
        opts = ChunkingOptions(max_characters=15)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td rowspan="0">Region</td><td>xxxxxxxxxxxxx</td></tr>
              <tr><td>yyyyyyyyyyyyy</td></tr>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            ("Region", "<table><tr><td>Region</td></tr></table>"),
            ("xxxxxxxxxxxxx", "<table><tr><td>xxxxxxxxxxxxx</td></tr></table>"),
            ("yyyyyyyyyyyyy", "<table><tr><td/><td>yyyyyyyyyyyyy</td></tr></table>"),
        ]
        # -- the covering cell supplies geometry without re-splitting its text --
        combined_text = " ".join(text for text, _ in chunks)
        assert combined_text.count("Region") == 1
        for word in ("xxxxxxxxxxxxx", "yyyyyyyyyyyyy"):
            assert combined_text.count(word) == 1

    def and_it_bounds_a_rowspan_0_header_to_its_own_thead_instead_of_the_whole_table(self):
        """`rowspan="0"` spans every remaining row in its OWN row-group, not the whole table. A
        one-row `<thead>` closes the header's span there; the following `<tbody>` must still
        chunk normally instead of being swallowed into one unbounded group with the header."""
        opts = ChunkingOptions(max_characters=200)
        body_rows = "".join(f"<tr><td>{i:040d}</td></tr>" for i in range(50))
        html_table = HtmlTable.from_html_text(
            f"""
            <table>
              <thead><tr><th rowspan="0">Header</th></tr></thead>
              <tbody>{body_rows}</tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) > 1
        for _, html in chunks:
            assert len(html) < 300
        # -- the header's one-row group is emitted alone, with an implicit rowspan (no attribute) --
        assert chunks[0][1] == "<table><tr><td>Header</td></tr></table>"
        assert chunks[0][1].count("<tr>") == 1

    def and_it_bounds_a_rowspan_0_header_even_when_a_huge_window_would_otherwise_merge_sections(
        self,
    ):
        """The row-group boundary must hold even when the character budget alone would happily
        pack the header and every body row into one chunk -- it is model-derived, not a lucky
        side-effect of a small `max_characters` accidentally forcing separate chunks."""
        opts = ChunkingOptions(max_characters=100_000)
        body_rows = "".join(f"<tr><td>{i:040d}</td></tr>" for i in range(50))
        html_table = HtmlTable.from_html_text(
            f"""
            <table>
              <thead><tr><th rowspan="0">Header</th></tr></thead>
              <tbody>{body_rows}</tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) == 2
        assert chunks[0][1] == "<table><tr><td>Header</td></tr></table>"
        assert chunks[1][1].count("<tr>") == 50

    def and_no_emitted_chunk_lets_a_span_reparse_across_its_source_row_group(self):
        """General invariant check: reparsing each emitted chunk must never reveal a `rowspan`
        binding rows that came from two different source row-groups -- if it did, the chunk's
        own `rowspan` count would exceed the rows the chunk actually has (or would have, on a
        different split), silently reintroducing the corruption this whole feature prevents."""
        opts = ChunkingOptions(max_characters=200)
        body_rows = "".join(f"<tr><td>{i:040d}</td></tr>" for i in range(50))
        html_table = HtmlTable.from_html_text(
            f"""
            <table>
              <thead><tr><th rowspan="0">Header</th></tr></thead>
              <tbody>{body_rows}</tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        for _, html in chunks:
            reparsed = HtmlTable.from_html_text(html)
            rows = list(reparsed.iter_rows())
            for idx, row in enumerate(rows):
                if row.max_rowspan is not None:
                    assert idx + row.max_rowspan - 1 < len(rows)

    def and_it_lets_a_positive_rowspan_reach_from_one_tbody_into_a_following_tfoot(self):
        """A positive `rowspan` declared inside one `<tbody>` may legitimately reach into a
        following `<tbody>` or `<tfoot>` -- that is valid HTML, the continuation row in the next
        section omits the covered column, relying on the earlier section's cell to still cover
        it. The overdeclared "5" is rewritten to "3", the table's actual total row count, since
        that is as far as it can truly reach, not to the tbody's own 2-row count."""
        opts = ChunkingOptions(max_characters=70)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tbody>
                <tr><td rowspan="5">AAAAAAAAAAAAAAAAAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>
                <tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>
              </tbody>
              <tfoot>
                <tr><td>zzzzzzzzzzzzzzzzzzzz</td></tr>
              </tfoot>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        # -- the merged group (tbody + tfoot) is bigger than `max_characters`, so it's split on a
        # -- row boundary; the covering cell is re-materialized (rowspan="1") in the tfoot's own
        # -- fragment, which doesn't include the row that originally declared the span --
        assert chunks == [
            (
                "AAAAAAAAAAAAAAAAAAAA xxxxxxxxxxxxxxxxxxxx yyyyyyyyyyyyyyyyyyyy",
                "<table>"
                '<tr><td rowspan="2">AAAAAAAAAAAAAAAAAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>'
                "<tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>"
                "</table>",
            ),
            (
                "AAAAAAAAAAAAAAAAAAAA zzzzzzzzzzzzzzzzzzzz",
                "<table><tr><td>AAAAAAAAAAAAAAAAAAAA</td><td>zzzzzzzzzzzzzzzzzzzz</td></tr></table>",
            ),
        ]

    def and_it_merges_tbody_and_tfoot_into_one_chunk_when_a_huge_window_allows_it(self):
        """A positive `rowspan`'s reach across a `<tbody>`/`<tfoot>` boundary is not an artifact
        of a tight character budget -- with a window large enough to hold every row, the whole
        table (tbody + tfoot) is emitted as a single chunk, and the overdeclared "5" is rewritten
        to "4", the table's actual total row count."""
        opts = ChunkingOptions(max_characters=100_000)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tbody>
                <tr><td rowspan="5">AAAAAAAAAAAAAAAAAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>
                <tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>
              </tbody>
              <tfoot>
                <tr><td>zzzzzzzzzzzzzzzzzzzz</td></tr>
                <tr><td>wwwwwwwwwwwwwwwwwwww</td></tr>
              </tfoot>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            (
                "AAAAAAAAAAAAAAAAAAAA xxxxxxxxxxxxxxxxxxxx yyyyyyyyyyyyyyyyyyyy "
                "zzzzzzzzzzzzzzzzzzzz wwwwwwwwwwwwwwwwwwww",
                "<table>"
                '<tr><td rowspan="4">AAAAAAAAAAAAAAAAAAAA</td><td>xxxxxxxxxxxxxxxxxxxx</td></tr>'
                "<tr><td>yyyyyyyyyyyyyyyyyyyy</td></tr>"
                "<tr><td>zzzzzzzzzzzzzzzzzzzz</td></tr>"
                "<tr><td>wwwwwwwwwwwwwwwwwwww</td></tr>"
                "</table>",
            ),
        ]

    def and_it_splits_a_tbody_tfoot_spanning_group_through_the_public_chunk_by_title_path(self):
        """Same tbody-into-tfoot reach, exercised through the public `chunk_by_title()` entry
        point with a window too small to hold the whole merged group: every emitted chunk must
        still respect `max_characters`, and no cell text may be lost across the whole set."""
        pd = pytest.importorskip("pandas")
        html = (
            "<table>"
            "<tbody>"
            '<tr><td rowspan="5">alpha bravo charlie</td><td>delta echo foxtrot</td></tr>'
            "<tr><td>golf hotel india</td></tr>"
            "</tbody>"
            "<tfoot>"
            "<tr><td>juliet kilo lima</td></tr>"
            "<tr><td>mike november oscar</td></tr>"
            "</tfoot>"
            "</table>"
        )
        text = (
            "alpha bravo charlie delta echo foxtrot golf hotel india "
            "juliet kilo lima mike november oscar"
        )
        table = Table(text, metadata=ElementMetadata(text_as_html=html))

        chunks = chunk_by_title([table], max_characters=75)

        assert len(chunks) > 1
        for chunk in chunks:
            assert isinstance(chunk, TableChunk)
            assert len(chunk.text) <= 75
            html_out = chunk.metadata.text_as_html
            assert html_out is not None
            assert html_out.startswith("<table>")
            assert html_out.endswith("</table>")
            # -- the covering cell ("alpha bravo charlie") is re-materialized into whichever
            # -- fragment doesn't hold its origin row, so every row -- tbody or tfoot -- keeps
            # -- its correct column 0 value in every chunk that contains it --
            grid = pd.read_html(io.StringIO(html_out))[0].to_numpy().tolist()
            for row in grid:
                if row[1] in ("golf hotel india", "juliet kilo lima", "mike november oscar"):
                    assert row[0] == "alpha bravo charlie"
        # -- no cell text lost across the whole set of chunks -- the covering cell's own text is
        # -- allowed to repeat, once per fragment it spans, per the class docstring --
        combined_text = " ".join(chunk.text for chunk in chunks)
        for word in ("delta", "golf", "juliet", "mike"):
            assert combined_text.count(word) == 1

    def and_an_exactly_fitting_positive_rowspan_is_emitted_unchanged(self):
        """A `rowspan` whose declared value already matches its own row-group's row count is
        never rewritten -- the self-correction is a no-op whenever the declared value was
        already honest, so ordinary, correct tables see no behavior change at all."""
        opts = ChunkingOptions(max_characters=100)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td rowspan="2">A</td><td>B</td></tr>
              <tr><td>C</td></tr>
            </table>
            """
        )

        assert list(_HtmlTableSplitter.iter_subtables(html_table, opts)) == [
            (
                "A B C",
                '<table><tr><td rowspan="2">A</td><td>B</td></tr><tr><td>C</td></tr></table>',
            ),
        ]

    def and_it_lets_a_positive_thead_rowspan_reach_into_the_tbody_regardless_of_repetition(self):
        """A `<thead>` row's positive `rowspan` reaching into the `<tbody>` is valid HTML whether
        or not header repetition is configured -- `repeat_table_headers` only governs a
        *repeated copy* injected on a continuation chunk (see `_prepend_repeated_headers`), never
        the header's own original occurrence, which is bound by its true reach like any other
        row. Here that reach ("3") exactly matches the table's total row count, so nothing is
        clipped at all."""
        pd = pytest.importorskip("pandas")
        opts = ChunkingOptions(max_characters=200)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <thead><tr><th rowspan="3">Header</th><th>HX</th></tr></thead>
              <tbody>
                <tr><td>A</td><td>B</td></tr>
                <tr><td>C</td><td>D</td></tr>
              </tbody>
            </table>
            """
        )

        # -- header_row_count=0 (the default) means no repeat-header injection applies here --
        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            (
                "Header HX A B C D",
                "<table>"
                '<tr><td rowspan="3">Header</td><td>HX</td></tr>'
                "<tr><td>A</td><td>B</td></tr>"
                "<tr><td>C</td><td>D</td></tr>"
                "</table>",
            ),
        ]
        grid = pd.read_html(io.StringIO(chunks[0][1]))[0].to_numpy().tolist()
        assert [row[0] for row in grid] == ["Header"] * 3

    def and_it_lets_a_positive_span_from_a_tbody_bind_a_later_direct_row_of_the_same_key(self):
        """A `rowspan` declared inside an explicit `<tbody>` may legitimately reach into a
        following direct (sectionless) row -- valid HTML, and no different from reaching into
        another `<tbody>` or `<tfoot>`. Here the declared "2" already matches its true reach
        (the `<tbody>` row plus the one direct row after it), so nothing is clipped, and the two
        rows are packed into the same chunk as the unrelated leading "Lead" row since there's
        room for all three."""
        pd = pytest.importorskip("pandas")
        opts = ChunkingOptions(max_characters=200)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td>Lead</td><td>X</td></tr>
              <tbody><tr><td rowspan="2">Scoped</td><td>Inside</td></tr></tbody>
              <tr><td>After</td><td>Y</td></tr>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks == [
            (
                "Lead X Scoped Inside After Y",
                "<table>"
                "<tr><td>Lead</td><td>X</td></tr>"
                '<tr><td rowspan="2">Scoped</td><td>Inside</td></tr>'
                "<tr><td>After</td><td>Y</td></tr>"
                "</table>",
            ),
        ]
        grid = pd.read_html(io.StringIO(chunks[0][1]))[0].to_numpy().tolist()
        assert grid[1][0] == "Scoped"
        assert grid[2][:2] == ["Scoped", "After"]

    def and_it_does_not_let_a_clipped_span_bind_a_later_direct_row_of_the_same_key(self):
        """`_RowAccumulator` must compare a candidate group's row-group identity against the
        MOST RECENTLY accumulated row-group, not the first one ever added to this accumulator --
        a direct (sectionless) row before and after an explicit `<tbody>` both key by the same
        `<table>` element, so comparing against the first accumulated row can mistake a real
        transition (leaving the clipped tbody group) for "no change", letting the clipped span
        bind the trailing direct row it was never meant to cover. `rowspan="0"` is used here
        since it is the one span variety that still clips to its own row-group's end."""
        opts = ChunkingOptions(max_characters=200)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tr><td>Lead</td><td>X</td></tr>
              <tbody><tr><td rowspan="0">Scoped</td><td>Inside</td></tr></tbody>
              <tr><td>After</td><td>Y</td></tr>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert len(chunks) == 2
        for _, html in chunks:
            reparsed = HtmlTable.from_html_text(html)
            rows = list(reparsed.iter_rows())
            for idx, row in enumerate(rows):
                if row.max_rowspan is not None:
                    assert idx + row.max_rowspan - 1 < len(rows)
        # -- "Scoped"'s rowspan="0" is clipped to "1" (its own tbody has one row) --
        assert (
            chunks[0][1] == "<table><tr><td>Lead</td><td>X</td></tr>"
            "<tr><td>Scoped</td><td>Inside</td></tr></table>"
        )
        assert chunks[1][1] == "<table><tr><td>After</td><td>Y</td></tr></table>"

    def and_it_preserves_non_text_cell_content_when_correcting_a_clipped_rowspan(self):
        """`HtmlRow.html_clipped_to_rows()` must only ever touch the `rowspan` attribute -- a
        nested table, a hyperlink, an image-only cell, and any other cell attribute must survive
        a correction completely unchanged."""
        opts = ChunkingOptions(max_characters=100_000)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tbody>
                <tr>
                  <td rowspan="0">Group</td>
                  <td data-note="keep-me">
                    <table><tr><td>Q1</td><td>100</td></tr></table>
                    <a href="https://example.com/details">details</a>
                  </td>
                  <td><img src="chart.png" alt="Chart"/></td>
                </tr>
                <tr><td>Other</td><td>row</td><td>content</td></tr>
              </tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        # -- rowspan="0" always goes through the correction path, exercising this cell's
        # -- non-text content on every run, not only when a chunk boundary forces it --
        assert chunks == [
            (
                "Group Q1100details Other row content",
                "<table>"
                '<tr><td rowspan="2">Group</td>'
                "<td><table><tr><td>Q1</td><td>100</td></tr></table><a>details</a></td>"
                "<td><img/></td></tr>"
                "<tr><td>Other</td><td>row</td><td>content</td></tr>"
                "</table>",
            )
        ]

    def and_it_lets_the_theads_own_occurrence_bind_body_rows_it_legitimately_reaches(
        self,
    ):
        """`Region`'s `rowspan="3"` legitimately reaches from its own `<thead>` into the first
        two `<tbody>` rows -- valid HTML, and no different from any other cross-row-group reach.
        Those two rows share a chunk with it; the third (`Midwest Territory`) lands in its own
        continuation chunk with a REPEATED header copy that `_prepend_repeated_headers` injects
        (a separate artifact built from `row.source_html`/`row.html`, wrapped in its own real
        `<thead>`) -- and since only one header row is ever carried, that copy's `rowspan` is
        clipped away rather than reaching into `Midwest Territory`'s row.

        Verified by reparsing each chunk's own emitted HTML with `pandas.read_html` (which
        correctly honors `rowspan`/`colspan` when building a grid) and checking that no body
        value has been shifted into the wrong column -- a genuine geometry check, not just a
        string/row-count comparison."""
        pd = pytest.importorskip("pandas")
        html = (
            "<table>"
            "<thead>"
            '<tr><th rowspan="3">Region</th><th>Quarter</th></tr>'
            "</thead>"
            "<tbody>"
            "<tr><td>NW</td><td>Q1</td></tr>"
            "<tr><td>Southwest Territory</td><td>Q2</td></tr>"
            "<tr><td>Midwest Territory</td><td>Q3</td></tr>"
            "</tbody>"
            "</table>"
        )
        text = "Region Quarter NW Q1 Southwest Territory Q2 Midwest Territory Q3"
        table = Table(text, metadata=ElementMetadata(text_as_html=html))

        chunks = chunk_by_title([table], max_characters=60, repeat_table_headers=True)

        assert len(chunks) > 1
        for chunk in chunks:
            html_out = chunk.metadata.text_as_html
            assert html_out is not None
            grid = pd.read_html(io.StringIO(html_out))[0].to_numpy().tolist()
            for row in grid:
                if "NW" in row:
                    assert row[0] == "Region"
                    assert row[1] == "NW"
                    assert row[2] == "Q1"
                if "Southwest Territory" in row:
                    assert row[0] == "Region"
                    assert row[1] == "Southwest Territory"
                    assert row[2] == "Q2"
                if "Midwest Territory" in row:
                    # -- the repeated header's own rowspan was clipped away, so this row is not
                    # -- shifted by a stray "Region" column --
                    assert row[0] == "Midwest Territory"
                    assert row[1] == "Q3"
        # -- no cell text lost or duplicated across the whole set of chunks --
        combined_text = " ".join(chunk.text for chunk in chunks)
        for word in ("NW", "Southwest", "Midwest"):
            assert combined_text.count(word) == 1

    def and_it_reserves_repeated_header_space_for_every_oversized_rowspan_fragment(self):
        html = (
            "<table><thead>"
            '<tr><th rowspan="3">HHHHHHHHHHHHHHHHHHHH</th><th>x</th></tr>'
            "</thead><tbody>"
            f"<tr><td>{'a' * 30}</td></tr>"
            f"<tr><td>{'b' * 30}</td></tr>"
            "</tbody></table>"
        )
        table = Table(
            f"{'H' * 20} x {'a' * 30} {'b' * 30}",
            metadata=ElementMetadata(text_as_html=html),
        )

        chunks = chunk_by_title([table], max_characters=60, repeat_table_headers=True)

        assert len(chunks) > 1
        assert all(len(chunk.text) <= 60 for chunk in chunks)

    def and_it_preserves_a_rowspan_after_cell_splitting_an_oversized_group(self):
        """A cell-level fallback must keep covering columns for later rows."""
        html = (
            "<table><tbody>"
            '<tr><th rowspan="4">HHHHHHHHHHHHHHHHHHHH</th><th>x</th></tr>'
            f"<tr><td>{'a' * 30}</td></tr>"
            "<tr><td>VALUE</td></tr>"
            f"<tr><td>{'c' * 30}</td></tr>"
            "</tbody></table>"
        )
        table = Table(
            f"{'H' * 20} x {'a' * 30} VALUE {'c' * 30}",
            metadata=ElementMetadata(text_as_html=html),
        )

        chunks = chunk_by_title([table], max_characters=60, repeat_table_headers=True)

        assert all(len(chunk.text) <= 60 for chunk in chunks)
        value_chunk = next(chunk for chunk in chunks if "VALUE" in chunk.text)
        value_html = fragment_fromstring(value_chunk.metadata.text_as_html or "")
        value_row = next(row for row in value_html.xpath(".//tr") if "VALUE" in row.text_content())
        assert [cell.text_content() for cell in value_row.xpath("./td | ./th")] == [
            "HHHHHHHHHHHHHHHHHHHH",
            "VALUE",
        ]

    def and_it_places_cells_after_spans_expire_inside_an_oversized_group(self):
        """A later cell reuses an expired span's column while longer spans stay active."""
        pd = pytest.importorskip("pandas")
        html = (
            '<table><tr><td rowspan="5">ANCHOR</td><td rowspan="2">SHORT</td>'
            f"<td>{'x' * 80}</td></tr>"
            '<tr><td>one</td></tr><tr><td rowspan="2">NEW</td><td>two</td></tr>'
            "<tr><td>three</td></tr><tr><td>four</td></tr></table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        first_continuation = next(html for text, html in chunks if "one" in text)
        rows = fragment_fromstring(first_continuation).xpath(".//tr")
        assert [cell.text_content() for cell in rows[0].xpath("./td")] == [
            "ANCHOR",
            "SHORT",
            "one",
        ]
        assert [cell.text_content() for cell in rows[1].xpath("./td")] == ["NEW", "two"]
        assert [cell.text_content() for cell in rows[2].xpath("./td")] == ["three"]
        assert [cell.text_content() for cell in rows[3].xpath("./td")] == ["four", ""]
        grid = pd.read_html(io.StringIO(first_continuation))[0].to_numpy().tolist()
        assert grid[2][2] == "three"
        assert grid[3][1] == "four"

    @pytest.mark.parametrize("continuation_cell", ["", "<td/>"])
    def and_it_keeps_many_sparse_spans_across_a_cell_split(self, continuation_cell: str):
        """Hundreds of staggered expirations must not erase the long covering span."""
        span_count = 250
        continuation_rows = 500
        html = (
            f'<table><tr><td rowspan="{continuation_rows + 1}">ANCHOR</td>'
            + "".join(
                f'<td rowspan="{2 + 2 * ((i * 73) % span_count)}"/>' for i in range(span_count)
            )
            + f"<td>{'x' * 200}</td></tr>"
            + f"<tr>{continuation_cell}</tr>" * continuation_rows
            + "</table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=100)
            )
        )

        continuation = fragment_fromstring(chunks[-1][1])
        rows = continuation.xpath(".//tr")
        assert len(rows) == continuation_rows
        cells = rows[0].xpath("./td")
        assert len(cells) <= 3 + bool(continuation_cell)
        assert cells[0].text_content() == "ANCHOR"
        assert cells[0].get("rowspan") == str(continuation_rows)
        assert sum(int(cell.get("colspan", "1")) for cell in cells) == span_count + 1 + bool(
            continuation_cell
        )

    @pytest.mark.parametrize("wide_colspan", [2, 3])
    def and_it_skips_narrow_gaps_without_scanning_them_on_each_wide_cell(
        self, monkeypatch, wide_colspan: int
    ):
        """Repeated width-two cells have indexed lookup across many width-one gaps."""
        gaps = 500
        continuation_rows = 1000
        cells = "".join(
            f'<td rowspan="{2 + i % 7}"/><td rowspan="{continuation_rows + 1}"/>'
            for i in range(gaps)
        )
        html = (
            f'<table><tr><td rowspan="{continuation_rows + 1}">A</td>'
            f"{cells}<td>{'x' * 200}</td></tr>"
            + f'<tr><td colspan="{wide_colspan}"/></tr>' * continuation_rows
            + "</table>"
        )
        first_fit = _GapIndex._first_fit.__func__
        visits = 0

        def counted_first_fit(cls, node, cursor, width):
            nonlocal visits
            visits += 1
            return first_fit(cls, node, cursor, width)

        monkeypatch.setattr(_GapIndex, "_first_fit", classmethod(counted_first_fit))

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=100)
            )
        )

        assert visits < continuation_rows * 50
        assert len(fragment_fromstring(chunks[-1][1]).xpath(".//tr")) == continuation_rows

    def and_it_preserves_a_hole_before_a_surviving_span_at_a_fragment_boundary(self):
        """An expired left span must not move a surviving right span into its column."""
        html = (
            '<table><tr><td rowspan="2">LEFT</td><td rowspan="4">RIGHT</td>'
            f"<td>{'x' * 80}</td></tr>"
            f"<tr><td>{'y' * 80}</td></tr><tr/><tr><td>tail</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        assert chunks[-1] == (
            "RIGHT tail",
            '<table><tr><td/><td rowspan="2">RIGHT</td></tr><tr><td>tail</td></tr></table>',
        )

    def and_it_places_a_wide_cell_after_a_narrow_gap(self):
        """A wide cell must not overlap a live span beside an interior gap."""
        ledger = _ActiveSpanLedger()
        cell = HtmlCell(fragment_fromstring("<td/>"))
        placed = ledger.place([cell, cell, cell])
        ledger.add(
            [
                (_OpenSpan(0, 1, "LEFT", 3), placed[0][1]),
                (_OpenSpan(2, 1, "RIGHT", 3), placed[2][1]),
            ]
        )

        ledger.expire(1)
        crossing = HtmlCell(fragment_fromstring('<td colspan="3"/>'))
        placed_col, gap, _ = ledger.place([crossing])[0]
        assert placed_col == 3
        ledger.add([(_OpenSpan(placed_col, 3, "WIDE", 4), gap)])

        assert sorted(ledger.spans) == [0, 2, 3]
        assert ledger.expire(4) == [0, 2]
        assert ledger.place([cell])[0][0] == 0

    def and_it_does_not_resplit_a_long_covering_cell_on_every_row(self):
        """An oversized carry supplies blank geometry after its text was already split."""
        html = (
            f'<table><tr><td rowspan="301">{"z" * 700}</td><td>q</td></tr>'
            + "<tr><td>ab</td></tr>" * 300
            + "</table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )

        assert len(chunks) <= 20
        assert sum(text.count("z") for text, _html in chunks) == 700
        assert sum(text.count("ab") for text, _html in chunks) == 300
        assert all(len(text) <= 200 for text, _html in chunks)
        assert all(fragment_fromstring(chunk_html) is not None for _text, chunk_html in chunks)
        first_continuation = next(chunk_html for text, chunk_html in chunks if "ab" in text)
        assert (
            fragment_fromstring(first_continuation).xpath(".//tr[1]/td[1]")[0].text_content() == ""
        )

    def and_it_does_not_format_discarded_long_carry_on_every_row(self, monkeypatch):
        """A rejected text-bearing carry must not escape its full text per fragment."""
        long_text = "&" * 10_000
        html = (
            f'<table><tr><td rowspan="42">{html_stdlib.escape(long_text)}</td>'
            '<td rowspan="5">short</td><td>x</td></tr>'
            + ("<tr><td>" + "a" * 150 + "</td></tr>") * 40
            + "<tr><td>end</td></tr></table>"
        )
        original_format_td = chunking_base._format_td
        long_format_calls = 0

        def counted_format_td(text, colspan, rowspan=1):
            nonlocal long_format_calls
            if len(text) >= len(long_text):
                long_format_calls += 1
            return original_format_td(text, colspan, rowspan)

        monkeypatch.setattr(chunking_base, "_format_td", counted_format_td)
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )

        assert long_format_calls == 0
        assert sum(text.count("&") for text, _html in chunks) == len(long_text)
        assert sum(text.count("a" * 150) for text, _html in chunks) == 40
        assert all(len(text) <= 200 for text, _html in chunks)
        continuation = next(chunk_html for text, chunk_html in chunks if "a" * 150 in text)
        assert fragment_fromstring(continuation).xpath(".//tr[1]/td[1]")[0].text_content() == ""

    def and_it_does_not_format_discarded_long_carry_in_token_mode(self, monkeypatch):
        """An oversized token-mode carry has a one-time fit decision."""
        long_text = "&" * 10_000
        html = (
            f'<table><tr><td rowspan="32">{html_stdlib.escape(long_text)}</td><td>x</td></tr>'
            + ("<tr><td>" + "abcdef" * 25 + "</td></tr>") * 30
            + "<tr><td>end</td></tr></table>"
        )
        original_format_td = chunking_base._format_td
        long_format_calls = 0

        def counted_format_td(text, colspan, rowspan=1):
            nonlocal long_format_calls
            if len(text) >= len(long_text):
                long_format_calls += 1
            return original_format_td(text, colspan, rowspan)

        monkeypatch.setattr(chunking_base, "_format_td", counted_format_td)
        monkeypatch.setattr(ChunkingOptions, "measure", lambda _self, text: len(text))
        monkeypatch.setattr(_TextSplitter, "__call__", lambda _self, text: (text[:100], text[100:]))
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html),
                ChunkingOptions(max_tokens=200, tokenizer="unused-by-fake-measure"),
            )
        )

        assert long_format_calls == 0
        assert sum(text.count("&") for text, _html in chunks) == len(long_text)
        assert sum(text.count("abcdef" * 25) for text, _html in chunks) == 30
        assert all(fragment_fromstring(chunk_html) is not None for _text, chunk_html in chunks)

    def and_it_compacts_many_blank_cells_before_splitting_a_long_cell(self):
        """A wide empty scaffold must not reduce every text fragment to one character."""
        html = (
            "<table><tr>"
            + '<td rowspan="2"/>' * 100
            + f"<td>{'x' * 10_000}</td></tr>"
            + "<tr><td>TAIL</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )

        assert len(chunks) < 100
        assert sum(text.count("x") for text, _html in chunks) == 10_000
        assert sum(text.count("TAIL") for text, _html in chunks) == 1
        assert all(len(text) <= 500 for text, _html in chunks)
        first_cells = fragment_fromstring(chunks[0][1]).xpath(".//tr[1]/td")
        assert first_cells[0].get("colspan") == "100"

    def and_it_avoids_one_character_chunks_at_a_small_blank_scaffold_budget(self):
        """An infeasible blank scaffold must not govern every text continuation."""
        html = (
            "<table><tr>"
            + '<td rowspan="2"/>' * 100
            + f"<td>{'x' * 10_000}</td></tr>"
            + "<tr><td>TAIL</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        assert len(chunks) < 1000
        assert sum(text.count("x") for text, _html in chunks) == 10_000
        assert sum(text.count("TAIL") for text, _html in chunks) == 1
        assert sum(len(text) == 1 for text, _html in chunks) < 10

    def and_it_builds_blank_scaffolds_without_scanning_each_retained_span(self, monkeypatch):
        """Repeated oversized own rows need one blank run, not one cell per live span."""
        n_spans = n_rows = 100
        html = (
            "<table><tr>"
            + (f'<td rowspan="{n_rows + 1}"/>') * n_spans
            + f"<td>{'x' * 501}</td></tr>"
            + (f"<tr><td>{'y' * 501}</td></tr>") * n_rows
            + "</table>"
        )
        original_format_td = chunking_base._format_td
        blank_format_calls = 0

        def counted_format_td(text, colspan, rowspan=1):
            nonlocal blank_format_calls
            if not text:
                blank_format_calls += 1
            return original_format_td(text, colspan, rowspan)

        monkeypatch.setattr(chunking_base, "_format_td", counted_format_td)
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )

        assert blank_format_calls < 1000
        assert sum(text.count("x") for text, _html in chunks) == 501
        assert sum(text.count("y") for text, _html in chunks) == n_rows * 501
        assert any('colspan="100"' in chunk_html for _text, chunk_html in chunks)

    @pytest.mark.parametrize("own_len", [499, 501])
    def and_it_compacts_uniform_blank_spans_for_fitting_and_oversized_rows(
        self, monkeypatch, own_len
    ):
        """Both sides of the own-row size limit avoid one cell per blank span."""
        n_spans = n_rows = 100
        html = (
            "<table><tr>"
            + (f'<td rowspan="{n_rows + 1}"/>') * n_spans
            + f"<td>{'x' * 501}</td></tr>"
            + (f"<tr><td>{'y' * own_len}</td></tr>") * n_rows
            + "</table>"
        )
        original_format_td = chunking_base._format_td
        blank_format_calls = 0

        def counted_format_td(text, colspan, rowspan=1):
            nonlocal blank_format_calls
            if not text:
                blank_format_calls += 1
            return original_format_td(text, colspan, rowspan)

        monkeypatch.setattr(chunking_base, "_format_td", counted_format_td)
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )

        assert blank_format_calls < 1000
        assert sum(chunk_html.count("<td") for _text, chunk_html in chunks) < 1000
        assert sum(text.count("x") for text, _html in chunks) == 501
        assert sum(text.count("y") for text, _html in chunks) == n_rows * own_len

    @pytest.mark.parametrize(
        "variant", ["label", "two_expiries", "label_two_expiries", "label_gaps"]
    )
    @pytest.mark.parametrize("own_len", [498, 499, 400, 249, 501])
    def and_it_compacts_mixed_blank_covers_on_near_limit_rows(self, monkeypatch, variant, own_len):
        """Crossed labels, expiries, and gaps cannot restore per-span output growth."""
        n_spans = n_rows = 100
        label = f'<td rowspan="{n_rows + 1}">A</td>' if "label" in variant else ""
        blanks = "".join(
            f'<td rowspan="{n_rows if "two_expiries" in variant and i % 2 else n_rows + 1}"/>'
            + ("<td/>" if variant == "label_gaps" else "")
            for i in range(n_spans)
        )
        html = (
            f"<table><tr>{label}{blanks}<td>{'x' * 501}</td></tr>"
            + (f"<tr><td>{'y' * own_len}</td></tr>") * n_rows
            + "</table>"
        )
        original_format_td = chunking_base._format_td
        blank_format_calls = 0

        def counted_format_td(text, colspan, rowspan=1):
            nonlocal blank_format_calls
            if not text:
                blank_format_calls += 1
            return original_format_td(text, colspan, rowspan)

        monkeypatch.setattr(chunking_base, "_format_td", counted_format_td)
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )

        assert blank_format_calls < 2000
        assert sum(chunk_html.count("<td") for _text, chunk_html in chunks) < 2000
        assert sum(text.count("x") for text, _html in chunks) == 501
        assert sum(text.count("y") for text, _html in chunks) == n_rows * own_len

    def and_it_preserves_columns_when_packed_blank_spans_expire_at_different_rows(self):
        """Per-row blank geometry follows source expiry inside a packed fragment."""
        pd = pytest.importorskip("pandas")
        html = (
            '<table><tr><td rowspan="4"/><td rowspan="3"/><td>'
            + "x" * 201
            + "</td></tr><tr><td>ONE</td></tr><tr><td>TWO</td></tr>"
            + "<tr><td>THREE</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )
        continuation = next(chunk_html for text, chunk_html in chunks if "ONE" in text)
        grid = pd.read_html(io.StringIO(continuation))[0].to_numpy().tolist()

        assert grid[0][2] == "ONE"
        assert grid[1][2] == "TWO"
        assert grid[2][1] == "THREE"

    def and_it_keeps_a_label_over_packed_rows_with_mixed_expiries(self):
        """Compact blank scaffolds must leave a retained label's rowspan unobstructed."""
        pd = pytest.importorskip("pandas")
        html = (
            '<table><tr><td rowspan="4">LABEL</td><td rowspan="4"/>'
            '<td rowspan="3"/><td>' + "x" * 201 + "</td></tr>"
            "<tr><td>ONE</td></tr><tr><td>TWO</td></tr>"
            "<tr><td>THREE</td></tr></table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )
        continuation = next(chunk_html for text, chunk_html in chunks if "ONE" in text)
        grid = pd.read_html(io.StringIO(continuation))[0].to_numpy().tolist()

        assert [row[0] for row in grid] == ["LABEL"] * 3
        assert grid[0][3] == "ONE"
        assert grid[1][3] == "TWO"
        assert grid[2][2] == "THREE"

    @pytest.mark.parametrize("continuation_cell", ["", "<td/>"])
    def and_it_skips_adjacent_labels_already_covering_packed_rows(
        self, monkeypatch, continuation_cell
    ):
        """Packed blank scaffolds must not revisit each retained label per row."""
        span_count = 200
        continuation_rows = 400
        label_cells = "".join(
            f'<td rowspan="{continuation_rows + 1 - i % 2}">A</td>' for i in range(span_count)
        )
        html = (
            f"<table><tr>{label_cells}<td>{'x' * 501}</td></tr>"
            + f"<tr>{continuation_cell}</tr>" * continuation_rows
            + "</table>"
        )
        original_col = chunking_base._OpenSpan.col
        col_reads = 0

        def counted_col(span):
            nonlocal col_reads
            col_reads += 1
            return original_col.__get__(span, chunking_base._OpenSpan)

        monkeypatch.setattr(chunking_base._OpenSpan, "col", property(counted_col))
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )

        assert col_reads < 5000
        assert sum(chunk_html.count("<td") for _text, chunk_html in chunks) < 1500

    @pytest.mark.parametrize("own_text", ["", "v"])
    def and_it_packs_new_spans_under_mixed_expiry_labels(self, own_text):
        """Opening a short span per row must not re-emit every retained label."""
        span_count = 200
        continuation_rows = 400
        labels = "".join(
            f'<td rowspan="{continuation_rows + 1 - i % 2}">L</td>' for i in range(span_count)
        )
        html = (
            f"<table><tr>{labels}<td>{'x' * 801}</td></tr>"
            + f'<tr><td rowspan="2">{own_text}</td></tr>' * continuation_rows
            + "</table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=800)
            )
        )

        assert sum(chunk_html.count("<td") for _text, chunk_html in chunks) < 2000
        assert sum(text.count("L") for text, _html in chunks) < 1000
        own_copies = sum(text.count("v") for text, _html in chunks)
        assert continuation_rows * bool(own_text) <= own_copies < continuation_rows + 10

    @pytest.mark.parametrize("variant", ["early_expiry", "persistent_gaps"])
    @pytest.mark.parametrize("own_cell", ["", '<td rowspan="2"/>', '<td rowspan="2">v</td>'])
    def and_it_avoids_padding_each_sparse_row_between_label_runs(self, variant, own_cell):
        """Stable interior blank intervals occupy one bounded output rowspan."""
        span_count = 100
        continuation_rows = 200
        limit = 2 * span_count + 20
        labels = "".join(
            (
                f'<td rowspan="{2 if i % 2 == 0 else continuation_rows + 1}">L</td>'
                if variant == "early_expiry"
                else f'<td rowspan="{continuation_rows + 1}">L</td>'
                + ("<td/>" if i % 2 == 0 else "")
            )
            for i in range(span_count)
        )
        html = (
            f"<table><tr>{labels}<td>{'x' * (limit + 1)}</td></tr>"
            + f"<tr>{own_cell}</tr>" * continuation_rows
            + "</table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=limit)
            )
        )

        assert sum(fragment.count("<td") for _text, fragment in chunks) < 1000
        assert sum(text.count("x") for text, _html in chunks) == limit + 1
        assert sum(text.count("v") for text, _html in chunks) >= continuation_rows * (
            "v" in own_cell
        )

    def and_it_does_not_repeat_labels_between_empty_and_tiny_rows(self):
        """An empty row must not restart a full label carry every other row."""
        labels = 100
        rows = 200
        limit = 2 * labels - 1
        html = (
            "<table><tr>"
            + "".join(f'<td rowspan="{rows + 1 - i % 2}">L</td>' for i in range(labels))
            + f"<td>{'x' * (limit + 1)}</td></tr>"
            + "<tr></tr><tr><td>v</td></tr>" * (rows // 2)
            + "</table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=limit)
            )
        )

        assert sum(fragment.count("<td") for _text, fragment in chunks) < 1000
        assert sum(text.count("v") for text, _html in chunks) == rows // 2

    def and_it_does_not_repeat_one_window_filling_label(self):
        """One long label must not multiply across alternating empty and tiny rows."""
        rows = 600
        limit = 300
        html = (
            f'<table><tr><td rowspan="{rows + 1}">{"L" * limit}</td>'
            f"<td>{'x' * (limit + 1)}</td></tr>"
            + "<tr></tr><tr><td>v</td></tr>" * (rows // 2)
            + "</table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=limit)
            )
        )

        assert sum(text.count("L") for text, _html in chunks) == limit
        assert sum(text.count("v") for text, _html in chunks) == rows // 2
        assert sum(len(fragment) for _text, fragment in chunks) < 20_000

    def and_it_bounds_label_carry_with_a_custom_token_measure(self, monkeypatch):
        """Custom measurement still applies the sparse repetition policy."""
        labels = 100
        rows = 200
        opts = ChunkingOptions(max_tokens=labels + 1, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(opts, "measure", lambda text: len(text.split()))
        html = (
            "<table><tr>"
            + "".join(f'<td rowspan="{rows + 1 - i % 2}">L</td>' for i in range(labels))
            + "<td>x x</td></tr>"
            + "<tr><td>v</td></tr>" * rows
            + "</table>"
        )
        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert sum(fragment.count("<td") for _text, fragment in chunks) < 1000
        assert sum(text.count("v") for text, _html in chunks) == rows
        assert all(opts.measure(text) <= labels + 1 for text, _html in chunks)

    def and_it_avoids_remeasuring_stable_labels_when_short_labels_change(self, monkeypatch):
        """New two-row labels must not invalidate a full-cover measurement per row."""
        labels = 100
        rows = 200
        opts = ChunkingOptions(max_tokens=50, tokenizer="unused-by-fake-measure")
        measured_label_chars = 0

        def measured(text):
            nonlocal measured_label_chars
            measured_label_chars += text.count("L")
            return len(text.split())

        monkeypatch.setattr(opts, "measure", measured)
        html = (
            "<table><tr>"
            + "".join(f'<td rowspan="{rows + 1}">L</td>' for _ in range(labels))
            + "<td>x x</td></tr>"
            + f'<tr><td rowspan="2">{"v " * 48}v</td></tr>' * rows
            + "</table>"
        )
        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert measured_label_chars < 5000
        assert sum(text.count("v") for text, _html in chunks) == rows * 49

    @pytest.mark.parametrize("own_cell", ["<td>v</td>", '<td rowspan="2">v</td>'])
    def and_it_bounds_one_multiword_label_in_custom_token_mode(self, monkeypatch, own_cell):
        """One window-filling label is measured and emitted only a bounded number of times."""
        words = 100
        opts = ChunkingOptions(max_tokens=words, tokenizer="unused-by-fake-measure")
        measured_label_chars = 0

        def measured(text):
            nonlocal measured_label_chars
            measured_label_chars += text.count("L")
            return len(text.split())

        monkeypatch.setattr(opts, "measure", measured)
        html = (
            f'<table><tr><td rowspan="{2 * words + 1}">'
            + " ".join(["L"] * words)
            + "</td><td>x</td></tr>"
            + f"<tr></tr><tr>{own_cell}</tr>" * words
            + "</table>"
        )
        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert sum(len(fragment) for _text, fragment in chunks) < 10_000
        assert measured_label_chars < 1500
        # The original oversized row and one fitting continuation each carry the label.
        assert sum(text.count("L") for text, _html in chunks) == 2 * words
        assert sum(text.count("v") for text, _html in chunks) >= words

    @pytest.mark.parametrize("packed_start", [False, True])
    def and_it_budgets_new_token_mode_rowspan_carry(self, monkeypatch, packed_start):
        """A newly committed label charges later whole-candidate probes in either path."""
        words = 160
        rows = 500
        limit = 400
        opts = ChunkingOptions(max_tokens=limit, tokenizer="unused-by-fake-measure")
        measured_label_chars = 0

        def measured(text):
            nonlocal measured_label_chars
            measured_label_chars += text.count("L")
            return len(text.split())

        monkeypatch.setattr(opts, "measure", measured)
        label = f'<td rowspan="{rows + 1}">{" ".join(["L"] * words)}</td>'
        initial_row = "<tr><td>x</td></tr>" if packed_start else f"<tr>{label}<td>x</td></tr>"
        second_row = f"<tr>{label}<td>v</td></tr>" if packed_start else "<tr><td>v</td></tr>"
        html = f"<table>{initial_row}{second_row}" + "<tr><td>v</td></tr>" * (rows - 1) + "</table>"
        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert measured_label_chars < 5000
        assert sum(text.count("L") for text, _html in chunks) == words
        assert sum(text.count("v") for text, _html in chunks) == rows
        assert any("L" in text and "v" in text for text, _html in chunks)
        assert any("L" not in text and "v" in text for text, _html in chunks)
        assert len(chunks) < 20
        assert max(text.count("v") for text, _html in chunks if "L" not in text) > 100
        assert sum(fragment.count("<td") for _text, fragment in chunks) < 3 * rows
        assert all(opts.measure(text) <= limit for text, _html in chunks)
        pd = pytest.importorskip("pandas")
        for _text, fragment in chunks:
            grid = pd.read_html(io.StringIO(fragment))[0]
            for row in grid.itertuples(index=False, name=None):
                if "v" in row:
                    assert row.index("v") == 1

    def and_it_cancels_many_new_blanks_before_one_wide_cell(self):
        """Expired labels leave no overlapping blanks beneath a new colspan."""
        labels = 200
        limit = 4 * labels + 100
        html = (
            "<table><tr>"
            + '<td rowspan="2">L</td>' * labels
            + f'<td rowspan="4">R</td><td>{"x" * (limit - 2 * labels - 2)}</td>'
            + "</tr><tr><td>P</td></tr>"
            + f'<tr><td colspan="{labels}" rowspan="2">NEW</td></tr>'
            + "<tr></tr></table>"
        )
        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=limit)
            )
        )

        continuation = next(fragment for text, fragment in chunks if "NEW" in text)
        rows = fragment_fromstring(continuation).xpath(".//tr")
        new_cell = next(cell for cell in rows[1].xpath("./td") if cell.text_content() == "NEW")
        assert rows[1].xpath("./td[1]")[0] is new_cell
        assert new_cell.get("colspan") == str(labels)
        assert new_cell.get("rowspan") == "2"
        pd = pytest.importorskip("pandas")
        grid = pd.read_html(io.StringIO(continuation))[0].to_numpy().tolist()
        assert grid[1][0] == "NEW"
        assert grid[1][labels] == "R"
        assert sum(fragment.count("<td") for _text, fragment in chunks) < 3 * labels

    @pytest.mark.parametrize("own_cell", ["<td>v</td>", '<td rowspan="2">v</td>'])
    def and_it_budgets_packed_row_measurement_of_a_partial_label(self, monkeypatch, own_cell):
        """Successful packed fits cannot remeasure a carried prefix on every row."""
        label_words = 100
        rows = 200
        limit = 400
        opts = ChunkingOptions(max_tokens=limit, tokenizer="unused-by-fake-measure")
        measured_label_chars = 0

        def measured(text):
            nonlocal measured_label_chars
            measured_label_chars += text.count("L")
            return len(text.split())

        monkeypatch.setattr(opts, "measure", measured)
        html = (
            f'<table><tr><td rowspan="{rows + 1}">'
            + " ".join(["L"] * label_words)
            + "</td><td>"
            + " ".join(["x"] * limit)
            + "</td></tr>"
            + f"<tr>{own_cell}</tr>" * rows
            + "</table>"
        )
        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert measured_label_chars < 5000
        assert any(text.count("L") == label_words and "v" in text for text, _html in chunks)
        assert any("L" not in text and "v" in text for text, _html in chunks)
        assert sum(text.count("v") for text, _html in chunks) >= rows
        assert all(opts.measure(text) <= limit for text, _html in chunks)

    def and_it_preserves_columns_when_a_packed_row_opens_a_new_span(self):
        """A new own rowspan is clipped before later rows get compact blank geometry."""
        pd = pytest.importorskip("pandas")
        html = (
            f'<table><tr><td rowspan="4">{"z" * 201}</td><td>q</td></tr>'
            '<tr><td rowspan="2">NEW</td><td>ONE</td></tr>'
            "<tr><td>TWO</td></tr><tr><td>THREE</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )
        positions = {}
        for _text, chunk_html in chunks:
            for row in pd.read_html(io.StringIO(chunk_html))[0].to_numpy().tolist():
                for col, value in enumerate(row):
                    if value in {"ONE", "TWO", "THREE"}:
                        positions[value] = col

        assert positions == {"ONE": 2, "TWO": 2, "THREE": 1}

    def and_it_compacts_blank_runs_between_fitting_retained_labels(self):
        """Text-bearing spans retain their columns while nearby blanks coalesce."""
        pd = pytest.importorskip("pandas")
        html = (
            '<table><tr><td rowspan="3">A</td><td rowspan="3"/>'
            '<td rowspan="3">B</td><td rowspan="3"/><td>'
            + "x" * 501
            + "</td></tr><tr><td>ONE</td></tr><tr><td>TWO</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=500)
            )
        )
        continuation = next(chunk_html for text, chunk_html in chunks if "ONE" in text)
        grid = pd.read_html(io.StringIO(continuation))[0].to_numpy().tolist()

        assert [row[0] for row in grid] == ["A", "A"]
        assert [row[2] for row in grid] == ["B", "B"]
        assert [row[4] for row in grid] == ["ONE", "TWO"]

    def and_it_keeps_blank_carry_columns_on_every_packed_continuation_row(self):
        """A packed blank carry must span all of the source rows it covers."""
        pd = pytest.importorskip("pandas")
        html = (
            f'<table><tr><td rowspan="4">{"z" * 201}</td><td>q</td></tr>'
            "<tr><td>ONE</td></tr><tr><td>TWO</td></tr>"
            "<tr><td>THREE</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=200)
            )
        )

        continuation = next(chunk_html for text, chunk_html in chunks if "ONE" in text)
        grid = pd.read_html(io.StringIO(continuation))[0].to_numpy().tolist()
        assert [row[1] for row in grid] == ["ONE", "TWO", "THREE"]
        assert all(pd.isna(row[0]) for row in grid)
        assert all(
            row.xpath("./td[1]")[0].text_content() == ""
            for row in fragment_fromstring(continuation).xpath(".//tr")
        )

    def and_it_budgets_a_wide_own_cell_after_blank_carry(self):
        """A colspan's actual wrapper determines whether a reduced split budget works."""
        html = (
            '<table><tr><td rowspan="2">anchor</td><td>x</td></tr>'
            f'<tr><td colspan="2">{"x" * 1000}</td></tr></table>'
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        assert len(chunks) < 300
        assert sum(len(text) == 1 for text, _html in chunks) == 0
        assert sum(text.count("x") for text, _html in chunks) == 1001

    def and_it_keeps_html_markup_out_of_the_token_split_budget(self, monkeypatch):
        """Empty-cell HTML overhead has character units, not token units."""
        opts = ChunkingOptions(max_tokens=200, tokenizer="unused-by-fake-measure")
        monkeypatch.setattr(ChunkingOptions, "measure", lambda _self, text: len(text))
        monkeypatch.setattr(_TextSplitter, "__call__", lambda _self, text: (text[:100], text[100:]))
        original_row_splits = _HtmlTableSplitter._iter_row_splits
        budgets: list[int] = []

        def recorded_row_splits(self, row, maxlen):
            budgets.append(maxlen)
            yield from original_row_splits(self, row, maxlen)

        monkeypatch.setattr(_HtmlTableSplitter, "_iter_row_splits", recorded_row_splits)
        html = (
            "<table><tr>"
            + '<td rowspan="2"/>' * 20
            + f"<td>{'x' * 1000}</td></tr>"
            + "<tr><td>TAIL</td></tr></table>"
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(HtmlTable.from_html_text(html), opts))

        assert budgets
        assert all(budget == 200 for budget in budgets)
        assert sum(text.count("x") for text, _html in chunks) == 1000
        assert sum(text.count("TAIL") for text, _html in chunks) == 1

    def and_it_attaches_blank_carry_to_an_oversized_own_cell_fragment(self):
        """A blank covering cell must not become its own empty TableChunk."""
        html = (
            f'<table><tr><td rowspan="2">{"z" * 700}</td><td>q</td></tr>'
            f"<tr><td>{'a' * 300}</td></tr></table>"
        )
        table = Table(f"{'z' * 700} q {'a' * 300}", metadata=ElementMetadata(text_as_html=html))

        chunks = chunk_by_title([table], max_characters=200, repeat_table_headers=False)

        assert all(chunk.text for chunk in chunks)
        assert all(len(chunk.metadata.text_as_html or "") <= 200 for chunk in chunks)
        first_own_chunk = next(chunk for chunk in chunks if "a" in chunk.text)
        own_cells = fragment_fromstring(first_own_chunk.metadata.text_as_html or "").xpath(
            ".//tr/td"
        )
        assert own_cells[0].text_content() == ""
        assert own_cells[1].text_content()

    def and_it_measures_joined_text_when_row_fitting_uses_a_custom_measure(self, monkeypatch):
        """A non-additive measurement override still sees the full candidate text."""
        opts = ChunkingOptions(max_characters=3)
        measured: list[str] = []

        def count_words(text: str) -> int:
            measured.append(text)
            return len(text.split())

        monkeypatch.setattr(opts, "measure", count_words)
        table = HtmlTable.from_html_text(
            '<table><tr><td rowspan="3">anchor</td><td>one two</td></tr>'
            "<tr><td>three</td></tr><tr><td>four</td></tr></table>"
        )

        chunks = list(
            _HtmlTableSplitter(table, opts)._iter_oversized_group_splits(
                tuple(table.iter_rows()), 3
            )
        )

        assert [text for text, _html, _row in chunks] == ["anchor one two", "anchor three four"]
        assert "anchor three four" in measured
        assert all(len(text.split()) <= 3 for text, _html, _row in chunks)

    def and_it_tolerates_seeded_malformed_span_combinations(self):
        """Overlapping source spans must not crash table chunking or emit broken HTML."""
        for seed in range(100):
            rng = random.Random(seed)
            n_rows = rng.randint(2, 7)
            rows = [f'<tr><td rowspan="{n_rows}">ANCHOR</td><td>{"x" * 100}</td></tr>']
            for row_idx in range(1, n_rows):
                cells = [
                    f'<td colspan="{rng.choice((1, 2, 3, 5))}" '
                    f'rowspan="{rng.choice((0, 1, 2, 3, 9))}">v{row_idx}{cell_idx}</td>'
                    for cell_idx in range(rng.randint(0, 4))
                ]
                rows.append(f"<tr>{''.join(cells)}</tr>")
            table = HtmlTable.from_html_text(f"<table>{''.join(rows)}</table>")

            chunks = list(
                _HtmlTableSplitter.iter_subtables(table, ChunkingOptions(max_characters=60))
            )

            assert all(len(text) <= 60 for text, _html in chunks), seed
            assert all(fragment_fromstring(chunk_html) is not None for _text, chunk_html in chunks)

    def and_it_scopes_a_zero_rowspan_to_its_section_during_cell_fallback(self):
        """A positive span may continue into tfoot after a tbody zero span expires."""
        html = (
            '<table><tbody><tr><td rowspan="0">ZERO</td>'
            f"<td>{'x' * 80}</td></tr>"
            '<tr><td rowspan="2">LONG</td><td>body</td></tr></tbody>'
            "<tfoot><tr><td>TAIL</td></tr></tfoot></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        assert chunks[-1] == (
            "ZERO LONG body TAIL",
            '<table><tr><td>ZERO</td><td rowspan="2">LONG</td><td>body</td></tr>'
            "<tr><td>TAIL</td></tr></table>",
        )

    @pytest.mark.parametrize("zero_text", ["Z", ""])
    def and_it_bounds_an_own_zero_span_before_a_fragment_crosses_sections(self, zero_text: str):
        """The emitted zero span and the source ledger must end on the same tbody row."""
        html = (
            '<table><tbody><tr><td rowspan="4">A</td>'
            f"<td>{'x' * 80}</td></tr>"
            f'<tr><td rowspan="0">{zero_text}</td><td>B</td></tr>'
            "<tr><td>C</td></tr></tbody><tfoot><tr><td>TARGET</td></tr></tfoot></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        rows = fragment_fromstring(chunks[-1][1]).xpath(".//tr")
        assert len(rows) == 3
        assert rows[0].xpath("./td")[0].get("rowspan") == "3"
        assert rows[0].xpath("./td")[1].get("rowspan") == "2"
        assert rows[0].xpath("./td")[1].text_content() == zero_text
        assert [cell.text_content() for cell in rows[-1].xpath("./td")] == ["TARGET"]

    def and_it_bounds_a_zero_span_appended_to_an_open_fragment(self):
        html = (
            '<table><tbody><tr><td rowspan="4">A</td>'
            f"<td>{'x' * 80}</td></tr>"
            '<tr><td>PRE</td></tr><tr><td rowspan="0">Z</td><td>C</td></tr>'
            "</tbody><tfoot><tr><td>TARGET</td></tr></tfoot></table>"
        )

        chunks = list(
            _HtmlTableSplitter.iter_subtables(
                HtmlTable.from_html_text(html), ChunkingOptions(max_characters=50)
            )
        )

        assert chunks[-1] == (
            "A PRE Z C TARGET",
            '<table><tr><td rowspan="3">A</td><td>PRE</td></tr>'
            "<tr><td>Z</td><td>C</td></tr><tr><td>TARGET</td></tr></table>",
        )

    def and_it_bounds_a_positive_rowspan_whose_own_row_is_oversized_even_alone(self):
        """`Region`'s `rowspan="3"` exactly reaches the table's last row, so it opens a 3-row
        group (thead + both tbody rows), not a singleton -- but its own row alone (with the huge
        second cell) is too big to fit even by itself, so the group degrades all the way to
        `_CellAccumulator`, which serializes a cell's real `.html` including its original
        `rowspan`. That span must be bounded before reaching the row splitter, or it survives
        uncorrected into the sub-chunk even though `Region` is now emitted alone."""
        opts = ChunkingOptions(max_characters=20)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <thead>
                <tr>
                  <th rowspan="3">Region</th><th>zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz</th>
                </tr>
              </thead>
              <tbody>
                <tr><td>NW</td><td>Q1</td></tr>
                <tr><td>SW</td><td>Q2</td></tr>
              </tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        # -- "Region"'s own cell-level sub-chunk carries no rowspan claim at all --
        assert chunks[0] == ("Region", "<table><tr><td>Region</td></tr></table>")

    def and_it_bounds_a_rowspan_0_in_a_multi_cell_oversized_singleton_row(self):
        """Same reachable gap as the positive-rowspan case above, for `rowspan="0"` specifically
        -- HTML's own "spans every remaining row" form, which this codebase always treats as
        clipped (there is no literal count to fall back on)."""
        opts = ChunkingOptions(max_characters=20)
        html_table = HtmlTable.from_html_text(
            """
            <table>
              <tbody>
                <tr>
                  <td rowspan="0">Region</td><td>zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz</td>
                </tr>
              </tbody>
            </table>
            """
        )

        chunks = list(_HtmlTableSplitter.iter_subtables(html_table, opts))

        assert chunks[0] == ("Region", "<table><tr><td>Region</td></tr></table>")

    def and_it_bounds_a_singleton_oversized_rows_span_through_chunk_by_title_and_reconstruction(
        self,
    ):
        """End-to-end through the public `chunk_by_title()` entry point, then back through
        `reconstruct_table_from_chunks()` -- the actual round-trip a caller performs -- reparsing
        the reconstructed table with `pandas.read_html()` (which honors `rowspan`/`colspan` when
        building a grid) to catch real column-shift corruption, not just inspect chunk strings."""
        pd = pytest.importorskip("pandas")
        html = (
            "<table>"
            "<thead>"
            '<tr><th rowspan="3">Region</th><th>' + "z" * 150 + "</th></tr>"
            "</thead>"
            "<tbody>"
            "<tr><td>NW</td><td>Q1</td></tr>"
            "<tr><td>Southwest Territory</td><td>Q2</td></tr>"
            "</tbody>"
            "</table>"
        )
        text = "Region " + "z" * 150 + " NW Q1 Southwest Territory Q2"
        table = Table(text, metadata=ElementMetadata(text_as_html=html))

        chunks = chunk_by_title([table], max_characters=50, repeat_table_headers=False)
        [reconstructed] = reconstruct_table_from_chunks(chunks)

        html_out = reconstructed.metadata.text_as_html
        assert html_out is not None
        grid = pd.read_html(io.StringIO(html_out))[0].to_numpy().tolist()
        # -- The first emitted singleton is clipped before the split z-cell fragments.
        # -- The source span still covers the two body rows, so a later fragment restores
        # -- its header context with a new rowspan bounded to those two rows. --
        assert grid[0][0] == "Region"
        for row in grid[1:9]:
            assert row[0] != "Region", f"a later row still carries Region's uncorrected span: {row}"
        for row in grid:
            if "NW" in row:
                assert row == ["Region", "NW", "Q1"]
            if "Southwest Territory" in row:
                assert row == ["Region", "Southwest Territory", "Q2"]
        # -- the header text is repeated once as context for the body fragment --
        combined_text = reconstructed.text
        assert combined_text.count("Region") == 2
        assert combined_text.count("NW") == 1
        assert combined_text.count("Southwest") == 1


class Describe_TextSplitter:
    """Unit-test suite for `unstructured.chunking.base._TextSplitter` objects."""

    def it_splits_on_a_preferred_separator_when_it_can(self):
        opts = ChunkingOptions(max_characters=50, text_splitting_separators=("\n", " "), overlap=10)
        split = _TextSplitter(opts)
        text = (
            "Lorem ipsum dolor amet consectetur adipiscing.  \n  In rhoncus ipsum sed lectus porta."
        )

        s, remainder = split(text)

        # -- trailing whitespace is stripped from split --
        assert s == "Lorem ipsum dolor amet consectetur adipiscing."
        # -- leading whitespace is stripped from remainder
        # -- overlap is separated by single space
        # -- overlap-prefix is computed on arbitrary character boundary
        # -- overlap-prefix len includes space separator (text portion is one less than specified)
        assert remainder == "ipiscing. In rhoncus ipsum sed lectus porta."
        # --
        s, remainder = split(remainder)
        assert s == "ipiscing. In rhoncus ipsum sed lectus porta."
        assert remainder == ""

    def and_it_splits_on_the_next_available_separator_when_the_first_is_not_available(self):
        opts = ChunkingOptions(max_characters=40, text_splitting_separators=("\n", " "), overlap=10)
        split = _TextSplitter(opts)
        text = (
            "Lorem ipsum dolor amet consectetur adipiscing. In rhoncus ipsum sed lectus porta"
            " volutpat."
        )

        s, remainder = split(text)
        assert s == "Lorem ipsum dolor amet consectetur"
        assert remainder == "nsectetur adipiscing. In rhoncus ipsum sed lectus porta volutpat."
        # --
        s, remainder = split(remainder)
        assert s == "nsectetur adipiscing. In rhoncus ipsum"
        assert remainder == "cus ipsum sed lectus porta volutpat."
        # --
        s, remainder = split(remainder)
        assert s == "cus ipsum sed lectus porta volutpat."
        assert remainder == ""

    def and_it_splits_on_an_arbitrary_character_as_a_last_resort(self):
        opts = ChunkingOptions(max_characters=30, text_splitting_separators=("\n", " "), overlap=10)
        split = _TextSplitter(opts)
        text = "Loremipsumdolorametconsecteturadipiscingelit. In rhoncus ipsum sed lectus porta."

        s, remainder = split(text)
        assert s == "Loremipsumdolorametconsectetur"
        assert remainder == "onsecteturadipiscingelit. In rhoncus ipsum sed lectus porta."
        # --
        s, remainder = split(remainder)
        assert s == "onsecteturadipiscingelit. In"
        assert remainder == "gelit. In rhoncus ipsum sed lectus porta."
        # --
        s, remainder = split(remainder)
        assert s == "gelit. In rhoncus ipsum sed"
        assert remainder == "ipsum sed lectus porta."

    @pytest.mark.parametrize(
        "text",
        [
            "Lorem ipsum dolor amet consectetur adipiscing.",  # 46-chars
            "Lorem ipsum dolor.",  # 18-chars
        ],
    )
    def it_does_not_split_a_string_that_is_not_longer_than_maxlen(self, text: str):
        opts = ChunkingOptions(max_characters=46, overlap=10)
        split = _TextSplitter(opts)

        s, remainder = split(text)

        assert s == text
        assert remainder == ""

    def it_fills_the_window_when_falling_back_to_an_arbitrary_character_split(self):
        opts = ChunkingOptions(max_characters=38, overlap=10)
        split = _TextSplitter(opts)
        text = "Loremipsumdolorametconsecteturadipiscingelit. In rhoncus ipsum sed lectus porta."

        s, _ = split(text)

        assert s == "Loremipsumdolorametconsecteturadipisci"
        assert len(s) == 38

    @pytest.mark.parametrize("separators", [("\n", " "), (" ",)])
    def it_strips_whitespace_around_the_split(self, separators: Sequence[str]):
        opts = ChunkingOptions(max_characters=50, text_splitting_separators=separators, overlap=10)
        split = _TextSplitter(opts)
        text = "Lorem ipsum dolor amet consectetur adipiscing.   \n\n In rhoncus ipsum sed lectus."
        #       |-------------------------------------------------^  50-chars

        s, remainder = split(text)

        assert s == "Lorem ipsum dolor amet consectetur adipiscing."
        assert remainder == "ipiscing. In rhoncus ipsum sed lectus."

    def but_it_does_not_split_off_a_fragment_no_longer_than_the_overlap(self):
        # -- an inter-chunk overlap prefix (overlap_all) is joined to the next element by a blank
        # -- line; splitting on that blank line would emit a chunk holding only the overlap --
        opts = ChunkingOptions(max_characters=50, overlap=10)
        split = _TextSplitter(opts)
        text = "nsectetur.\n\nIn rhoncus ipsum sed lectus porta volutpat, ut aliquet magna."

        s, remainder = split(text, len("nsectetur.\n\n"))

        assert s == "nsectetur.\n\nIn rhoncus ipsum sed lectus porta"
        assert remainder == "tus porta volutpat, ut aliquet magna."

    def it_keeps_a_short_genuine_fragment(self):
        split = _TextSplitter(ChunkingOptions(max_characters=11, overlap=10))
        text = "abcdefghij" + " " * 20 + "z"

        fragment, remainder = split(text)

        assert fragment == "abcdefghij"
        assert remainder == "bcdefghij z"


class Describe_CellAccumulator:
    """Unit-test suite for `unstructured.chunking.base._CellAccumulator`."""

    def it_is_empty_on_construction(self):
        accum = _CellAccumulator(maxlen=100)

        assert accum._cells == []

    def it_accumulates_elements_added_to_it(self):
        td = fragment_fromstring("<td>foobar</td>")
        cell = HtmlCell(td)
        accum = _CellAccumulator(maxlen=100)

        accum.add_cell(cell)

        assert accum._cells == [cell]

    def it_checks_runs_of_empty_cells_in_constant_measurement_work(self):
        measured_texts: list[str] = []

        def measure(text: str) -> int:
            measured_texts.append(text)
            return len(text)

        accum = _CellAccumulator(maxlen=10, measure=measure)
        empty_cell = HtmlCell(fragment_fromstring("<td/>"))

        for _ in range(10):
            assert accum.will_fit(empty_cell) is True
            accum.add_cell(empty_cell)

        assert accum.will_fit(empty_cell) is False
        assert measured_texts == [""]

    def and_it_reuses_the_measured_candidate_when_adding_a_cell(self):
        measured_texts: list[str] = []

        def measure(text: str) -> int:
            measured_texts.append(text)
            return len(text)

        accum = _CellAccumulator(maxlen=10, measure=measure)
        cell = HtmlCell(fragment_fromstring("<td>abc</td>"))

        assert accum.will_fit(cell) is True
        assert accum.will_fit(cell) is True
        accum.add_cell(cell)

        assert measured_texts == ["", "abc"]

    @pytest.mark.parametrize(
        ("cell_html", "expected_value"),
        [
            ("<td/>", True),
            ("<td>Lorem Ipsum.</td>", True),
            ("<td>Lorem Ipsum dolor sit.</td>", True),
            ("<td>Lorem Ipsum dolor sit amet.</td>", False),
        ],
    )
    def it_will_fit_a_cell_with_text_shorter_than_maxlen_when_empty(
        self, cell_html: str, expected_value: bool
    ):
        accum = _CellAccumulator(maxlen=25)
        cell = HtmlCell(fragment_fromstring(cell_html))

        print(f"{cell.text=}")

        assert accum.will_fit(cell) is expected_value

    @pytest.mark.parametrize(
        ("cell_html", "expected_value"),
        [
            ("<td/>", True),  # -- 0 --
            ("<td>Lorem Ipsum.</td>", True),  # -- 12 --
            ("<td>Lorem Ipsum amet.</td>", True),  # -- 17 --
            ("<td>Lorem Ipsum dolor.</td>", False),  # -- 18 --
            ("<td>Lorem Ipsum dolor sit amet.</td>", False),  # -- 27 --
        ],
    )
    def and_it_will_fit_a_cell_with_text_shorter_than_remaining_space_when_not_empty(
        self, cell_html: str, expected_value: bool
    ):
        accum = _CellAccumulator(maxlen=44)
        accum.add_cell(HtmlCell(fragment_fromstring("<td>abcdefghijklmnopqrstuvwxyz</td>")))
        # -- remaining space is 44 - 26 = 18; max new cell text len is 17 --
        cell = HtmlCell(fragment_fromstring(cell_html))

        assert accum.will_fit(cell) is expected_value

    def it_generates_a_TextAndHtml_pair_and_resets_itself_to_empty_when_flushed(self):
        accum = _CellAccumulator(maxlen=100)
        accum.add_cell(HtmlCell(fragment_fromstring("<td>abcde fghij klmno</td>")))

        text, html = next(accum.flush())

        assert text == "abcde fghij klmno"
        assert html == "<table><tr><td>abcde fghij klmno</td></tr></table>"
        assert accum._cells == []

    def and_the_HTML_contains_as_many_cells_as_were_accumulated(self):
        accum = _CellAccumulator(maxlen=100)
        accum.add_cell(HtmlCell(fragment_fromstring("<td>abcde fghij klmno</td>")))
        accum.add_cell(HtmlCell(fragment_fromstring("<td>pqrst uvwxy z</td>")))

        text, html = next(accum.flush())

        assert text == "abcde fghij klmno pqrst uvwxy z"
        assert html == "<table><tr><td>abcde fghij klmno</td><td>pqrst uvwxy z</td></tr></table>"
        assert accum._cells == []

    def but_it_does_not_generate_a_TextAndHtml_pair_when_empty(self):
        accum = _CellAccumulator(maxlen=100)

        with pytest.raises(StopIteration):
            next(accum.flush())


class Describe_RowAccumulator:
    """Unit-test suite for `unstructured.chunking.base._RowAccumulator`."""

    def it_is_empty_on_construction(self):
        accum = _RowAccumulator(maxlen=100)

        assert accum._rows == []
        assert accum._row_text_len == 0

    def it_accumulates_rows_added_to_it(self):
        accum = _RowAccumulator(maxlen=100)
        row = HtmlRow(fragment_fromstring("<tr><td>foo</td><td>bar</td></tr>"))

        accum.add_rows([row])

        assert accum._rows == [row]
        assert accum._row_text_len == len("foo bar")

    def and_it_uses_the_configured_measurement_units_for_remaining_space(self):
        accum = _RowAccumulator(maxlen=3, measure=lambda text: len(text.split()))
        row = HtmlRow(fragment_fromstring("<tr><td>supercalifragilisticexpialidocious</td></tr>"))

        assert accum.will_fit([row]) is True
        accum.add_rows([row])

        # -- one token of text plus one separator leaves one token of space --
        assert accum._remaining_space == 1
        assert accum._row_text_len == 1

    @pytest.mark.parametrize(
        ("row_html", "expected_value"),
        [
            ("<tr/>", True),  # -- 0 --
            ("<tr><td/></tr>", True),  # -- 0 --
            ("<tr><td>Lorem Ipsum.</td></tr>", True),  # -- 12 --
            ("<tr><td>Lorem Ipsum dolor sit</td></tr>", True),  # -- 21 --
            ("<tr><td>Lorem</td><td>Sit amet</td></tr>", True),  # -- 14 --
            ("<tr><td>Lorem Ipsum dolor sit amet.</td></tr>", False),  # -- 27 --
            ("<tr><td>Lorem Ipsum</td><td>Dolor sit.</td></tr>", False),  # -- 22 --
        ],
    )
    def it_will_fit_a_row_with_text_shorter_than_maxlen_when_empty(
        self, row_html: str, expected_value: bool
    ):
        accum = _RowAccumulator(maxlen=21)
        row = HtmlRow(fragment_fromstring(row_html))

        assert accum.will_fit([row]) is expected_value

    @pytest.mark.parametrize(
        ("row_html", "expected_value"),
        [
            ("<tr/>", True),  # -- 0 --
            ("<tr><td/></tr>", True),  # -- 0 --
            ("<tr><td>Lorem Ipsum.</td></tr>", True),  # -- 12 --
            ("<tr><td>Lorem Ipsum dolor sit</td></tr>", True),  # -- 21 --
            ("<tr><td>Lorem</td><td>Sit amet</td></tr>", True),  # -- 14 --
            ("<tr><td>Lorem Ipsum dolor sit amet.</td></tr>", False),  # -- 27 --
            ("<tr><td>Lorem Ipsum</td><td>Dolor sit.</td></tr>", False),  # -- 22 --
        ],
    )
    def and_it_will_fit_a_row_with_text_shorter_than_remaining_space_when_not_empty(
        self, row_html: str, expected_value: bool
    ):
        """There is no overhead beyond row HTML for additional rows."""
        accum = _RowAccumulator(maxlen=48)
        accum.add_rows(
            [HtmlRow(fragment_fromstring("<tr><td>abcdefghijklmnopqrstuvwxyz</td></tr>"))]
        )
        # -- remaining space is 48 - 26 = 21 --
        row = HtmlRow(fragment_fromstring(row_html))

        assert accum.will_fit([row]) is expected_value

    def it_generates_a_TextAndHtml_pair_and_resets_itself_to_empty_when_flushed(self):
        accum = _RowAccumulator(maxlen=100)
        accum.add_rows([HtmlRow(fragment_fromstring("<tr><td>abcde fghij klmno</td></tr>"))])

        text, html = next(accum.flush())

        assert text == "abcde fghij klmno"
        assert html == "<table><tr><td>abcde fghij klmno</td></tr></table>"
        assert accum._rows == []
        assert accum._row_text_len == 0

    def and_the_HTML_contains_as_many_rows_as_were_accumulated(self):
        accum = _RowAccumulator(maxlen=100)
        accum.add_rows([HtmlRow(fragment_fromstring("<tr><td>abcde fghij klmno</td></tr>"))])
        accum.add_rows([HtmlRow(fragment_fromstring("<tr><td>pqrst uvwxy z</td></tr>"))])

        text, html = next(accum.flush())

        assert text == "abcde fghij klmno pqrst uvwxy z"
        assert html == (
            "<table><tr><td>abcde fghij klmno</td></tr><tr><td>pqrst uvwxy z</td></tr></table>"
        )
        assert accum._rows == []
        assert accum._row_text_len == 0

    def but_it_does_not_generate_a_TextAndHtml_pair_when_empty(self):
        accum = _RowAccumulator(maxlen=100)

        with pytest.raises(StopIteration):
            next(accum.flush())


# ================================================================================================
# PRE-CHUNK COMBINER
# ================================================================================================


class DescribePreChunkCombiner:
    """Unit-test suite for `unstructured.chunking.base.PreChunkCombiner`."""

    def it_combines_sequential_small_pre_chunks(self):
        opts = ChunkingOptions(max_characters=250, combine_text_under_n_chars=250)
        pre_chunks = [
            PreChunk(
                [
                    Title("Lorem Ipsum"),  # 11
                    Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),  # 55
                ],
                overlap_prefix="",
                opts=opts,
            ),
            PreChunk([Table("Heading\nCell text")], overlap_prefix="", opts=opts),
            PreChunk(
                [
                    Title("Mauris Nec"),  # 10
                    Text("Mauris nec urna non augue vulputate consequat eget et nisi."),  # 59
                ],
                overlap_prefix="",
                opts=opts,
            ),
            PreChunk(
                [
                    Title("Sed Orci"),  # 8
                    Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),  # 63
                ],
                overlap_prefix="",
                opts=opts,
            ),
        ]

        pre_chunk_iter = PreChunkCombiner(pre_chunks, opts=opts).iter_combined_pre_chunks()

        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
        ]
        pre_chunk = next(pre_chunk_iter)
        assert pre_chunk._elements == [Table("Heading\nCell text")]
        pre_chunk = next(pre_chunk_iter)
        assert pre_chunk._elements == [
            Title("Mauris Nec"),
            Text("Mauris nec urna non augue vulputate consequat eget et nisi."),
            Title("Sed Orci"),
            Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),
        ]
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)

    def it_respects_the_specified_combination_threshold(self):
        opts = ChunkingOptions(max_characters=250, combine_text_under_n_chars=80)
        pre_chunks = [
            PreChunk(  # 68
                [
                    Title("Lorem Ipsum"),  # 11
                    Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),  # 55
                ],
                overlap_prefix="",
                opts=opts,
            ),
            PreChunk(  # 71
                [
                    Title("Mauris Nec"),  # 10
                    Text("Mauris nec urna non augue vulputate consequat eget et nisi."),  # 59
                ],
                overlap_prefix="",
                opts=opts,
            ),
            # -- len == 139
            PreChunk(
                [
                    Title("Sed Orci"),  # 8
                    Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),  # 63
                ],
                overlap_prefix="",
                opts=opts,
            ),
        ]

        pre_chunk_iter = PreChunkCombiner(pre_chunks, opts=opts).iter_combined_pre_chunks()

        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
            Title("Mauris Nec"),
            Text("Mauris nec urna non augue vulputate consequat eget et nisi."),
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Sed Orci"),
            Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),
        ]
        # --
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)

    def it_respects_the_hard_maximum_window_length(self):
        opts = ChunkingOptions(max_characters=200, combine_text_under_n_chars=200)
        pre_chunks = [
            PreChunk(  # 68
                [
                    Title("Lorem Ipsum"),  # 11
                    Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),  # 55
                ],
                overlap_prefix="",
                opts=opts,
            ),
            PreChunk(  # 71
                [
                    Title("Mauris Nec"),  # 10
                    Text("Mauris nec urna non augue vulputate consequat eget et nisi."),  # 59
                ],
                overlap_prefix="",
                opts=opts,
            ),
            # -- len == 139
            PreChunk(
                [
                    Title("Sed Orci"),  # 8
                    Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),  # 63
                ],
                overlap_prefix="",
                opts=opts,
            ),
            # -- len == 214
        ]

        pre_chunk_iter = PreChunkCombiner(pre_chunks, opts=opts).iter_combined_pre_chunks()

        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
            Title("Mauris Nec"),
            Text("Mauris nec urna non augue vulputate consequat eget et nisi."),
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Sed Orci"),
            Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies."),
        ]
        # --
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)

    def it_accommodates_and_isolates_an_oversized_pre_chunk(self):
        """Such as occurs when a single element exceeds the window size."""
        opts = ChunkingOptions(max_characters=150, combine_text_under_n_chars=150)
        pre_chunks = [
            PreChunk([Title("Lorem Ipsum")], overlap_prefix="", opts=opts),
            PreChunk(  # 179
                [
                    Text(
                        "Lorem ipsum dolor sit amet consectetur adipiscing elit."  # 55
                        " Mauris nec urna non augue vulputate consequat eget et nisi."  # 60
                        " Sed orci quam, eleifend sit amet vehicula, elementum ultricies."  # 64
                    )
                ],
                overlap_prefix="",
                opts=opts,
            ),
            PreChunk([Title("Vulputate Consequat")], overlap_prefix="", opts=opts),
        ]

        pre_chunk_iter = PreChunkCombiner(
            pre_chunks, ChunkingOptions(max_characters=150, combine_text_under_n_chars=150)
        ).iter_combined_pre_chunks()

        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [Title("Lorem Ipsum")]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Text(
                "Lorem ipsum dolor sit amet consectetur adipiscing elit."
                " Mauris nec urna non augue vulputate consequat eget et nisi."
                " Sed orci quam, eleifend sit amet vehicula, elementum ultricies."
            )
        ]
        # --
        pre_chunk = next(pre_chunk_iter)
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [Title("Vulputate Consequat")]
        # --
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)


class Describe_PreChunkAccumulator:
    """Unit-test suite for `unstructured.chunking.base._PreChunkAccumulator`."""

    def it_generates_a_combined_PreChunk_when_flushed_and_resets_itself_to_empty(self):
        opts = ChunkingOptions(combine_text_under_n_chars=500)
        accum = _PreChunkAccumulator(opts=opts)

        pre_chunk = PreChunk(
            [
                Title("Lorem Ipsum"),
                Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
            ],
            overlap_prefix="elementum.",
            opts=opts,
        )
        assert accum.will_fit(pre_chunk)
        accum.add_pre_chunk(pre_chunk)

        pre_chunk = PreChunk(
            [
                Title("Mauris Nec"),
                Text("Mauris nec urna non augue vulputate consequat eget et nisi."),
            ],
            overlap_prefix="sit amet.",
            opts=opts,
        )
        assert accum.will_fit(pre_chunk)
        accum.add_pre_chunk(pre_chunk)

        pre_chunk = PreChunk(
            [
                Title("Sed Orci"),
                Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies quam."),
            ],
            overlap_prefix="consequat.",
            opts=opts,
        )
        assert accum.will_fit(pre_chunk)
        accum.add_pre_chunk(pre_chunk)

        pre_chunk_iter = accum.flush()

        # -- iterator generates exactly one pre_chunk --
        pre_chunk = next(pre_chunk_iter)
        with pytest.raises(StopIteration):
            next(pre_chunk_iter)
        # -- and it is a PreChunk containing all the elements --
        assert isinstance(pre_chunk, PreChunk)
        assert pre_chunk._elements == [
            Title("Lorem Ipsum"),
            Text("Lorem ipsum dolor sit amet consectetur adipiscing elit."),
            Title("Mauris Nec"),
            Text("Mauris nec urna non augue vulputate consequat eget et nisi."),
            Title("Sed Orci"),
            Text("Sed orci quam, eleifend sit amet vehicula, elementum ultricies quam."),
        ]
        # -- but only the first overlap-prefix --
        assert pre_chunk._overlap_prefix == "elementum."
        # -- and the prior flush emptied the accumulator --
        with pytest.raises(StopIteration):
            next(accum.flush())

    def but_it_does_not_generate_a_PreChunk_on_flush_when_empty(self):
        accum = _PreChunkAccumulator(opts=ChunkingOptions(max_characters=150))
        assert list(accum.flush()) == []


# ================================================================================================
# (SEMANTIC) BOUNDARY PREDICATES
# ================================================================================================


class Describe_is_on_next_page:
    """Unit-test suite for `unstructured.chunking.base.is_on_next_page()` function.

    `is_on_next_page()` is not itself a predicate, rather it returns a predicate on Element
    (`Callable[[Element], bool]`) that can be called repeatedly to detect section changes in an
    element stream.
    """

    @pytest.mark.parametrize(
        "element", [Text("abcd"), Text("efgh", metadata=ElementMetadata(page_number=4))]
    )
    def it_is_unconditionally_false_for_the_first_element(self, element: Element):
        """The first page never represents a page-break."""
        pred = is_on_next_page()
        assert not pred(element)

    def it_is_false_for_an_element_that_has_no_page_number(self):
        """An element with a `None` page-number is assumed to continue the current page."""
        pred = is_on_next_page()
        assert not pred(Text("abcd", metadata=ElementMetadata(page_number=1)))
        assert not pred(Text("efgh"))
        assert not pred(Text("ijkl"))

    def it_is_false_for_an_element_with_the_current_page_number(self):
        pred = is_on_next_page()
        assert not pred(Text("abcd", metadata=ElementMetadata(page_number=1)))
        assert not pred(Text("efgh"))
        assert not pred(Text("ijkl", metadata=ElementMetadata(page_number=1)))
        assert not pred(Text("mnop"))

    def it_assigns_page_number_1_to_a_first_element_that_has_no_page_number(self):
        pred = is_on_next_page()
        assert not pred(Text("abcd"))
        assert not pred(Text("efgh", metadata=ElementMetadata(page_number=1)))

    def it_distinguishes_zero_page_number_from_none_and_page_one(self):
        pred = is_on_next_page()
        assert not pred(Text("zero", metadata=ElementMetadata(page_number=0)))
        assert not pred(Text("still zero", metadata=ElementMetadata(page_number=0)))
        assert pred(Text("one", metadata=ElementMetadata(page_number=1)))

    def it_is_true_for_an_element_with_an_explicit_different_page_number(self):
        pred = is_on_next_page()
        assert not pred(Text("abcd", metadata=ElementMetadata(page_number=1)))
        assert pred(Text("efgh", metadata=ElementMetadata(page_number=2)))

    def and_it_is_true_even_when_that_page_number_is_lower(self):
        pred = is_on_next_page()
        assert not pred(Text("abcd", metadata=ElementMetadata(page_number=4)))
        assert pred(Text("efgh", metadata=ElementMetadata(page_number=2)))
        assert not pred(Text("ijkl", metadata=ElementMetadata(page_number=2)))
        assert not pred(Text("mnop"))
        assert pred(Text("qrst", metadata=ElementMetadata(page_number=3)))


class Describe_is_title:
    """Unit-test suite for `unstructured.chunking.base.is_title()` predicate."""

    def it_is_true_for_a_Title_element(self):
        assert is_title(Title("abcd"))

    @pytest.mark.parametrize(
        "element",
        [
            PageBreak(""),
            Table("Header Col 1  Header Col 2\nLorem ipsum   adipiscing"),
            Text("abcd"),
        ],
    )
    def and_it_is_false_for_any_other_element_subtype(self, element: Element):
        assert not is_title(element)
