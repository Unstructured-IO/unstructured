"""Test-suite for the `split_on_sentences` chunking option."""

from __future__ import annotations

import itertools
import re
from typing import Any, Callable

import pytest

from test_unstructured.unit_utils import Mock
from unstructured.chunking.base import (
    SENTENCE_BLOCK_CHARS,
    SENTENCE_BLOCK_CONTEXT_CHARS,
    SENTENCE_LOOKAHEAD_CHARS,
    SENTENCE_LOOKBACK_MAX_CHARS,
    ChunkingOptions,
    _TextSplitter,
)
from unstructured.chunking.basic import chunk_elements, iter_chunk_elements
from unstructured.chunking.by_page import chunk_by_page, iter_chunk_by_page
from unstructured.chunking.dispatch import chunk
from unstructured.chunking.title import chunk_by_title, iter_chunks_by_title
from unstructured.documents.elements import CodeSnippet, Element, NarrativeText, Table, Text
from unstructured.nlp import tokenize
from unstructured.partition.text import partition_text

SENTENCES = [
    "The company reported revenue of $3.5 million for the year.",
    "Dr. Smith said the U.S. market grew faster than expected.",
    "Costs rose too!",
    "Will the trend continue into the next quarter?",
    'The board said "we expect it to." Analysts were less certain.',
    "See Fig. 3 for a comparison with the previous five years.",
]
PROSE = " ".join(SENTENCES)


def _texts(chunks: list[Element]) -> list[str]:
    return [c.text for c in chunks]


def _ends_sentence(text: str) -> bool:
    return text.endswith((".", "!", "?", '"'))


# -- strategies ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "chunker",
    [
        chunk_elements,
        chunk_by_title,
        chunk_by_page,
        iter_chunk_elements,
        iter_chunks_by_title,
        iter_chunk_by_page,
    ],
)
def test_every_chunking_strategy_supports_the_option(chunker: Callable[..., Any]):
    text = "This is a test string. This is the second sentence. Here is the third."

    without = _texts(list(chunker([NarrativeText(text)], max_characters=30)))
    with_option = _texts(
        list(chunker([NarrativeText(text)], max_characters=30, split_on_sentences=True))
    )

    assert without == [
        "This is a test string. This is",
        "the second sentence. Here is",
        "the third.",
    ]
    assert with_option == [
        "This is a test string.",
        "This is the second sentence.",
        "Here is the third.",
    ]


def test_the_option_is_available_by_strategy_name_and_from_a_partitioner():
    dispatched = chunk([NarrativeText(PROSE)], "basic", max_characters=130, split_on_sentences=True)
    partitioned = partition_text(
        text=PROSE, chunking_strategy="basic", max_characters=130, split_on_sentences=True
    )

    assert len(dispatched) > 1
    assert all(_ends_sentence(t) for t in _texts(dispatched))
    assert _texts(partitioned) == _texts(dispatched)


@pytest.mark.parametrize(("arg", "expected"), [(True, True), (False, False), (None, False)])
def test_the_option_is_off_by_default(arg: bool | None, expected: bool):
    opts = ChunkingOptions(split_on_sentences=arg)

    assert opts.split_on_sentences is expected
    assert (opts.split_prose is not opts.split) is expected


def test_chunking_does_not_run_the_sentence_model_unless_asked(monkeypatch: pytest.MonkeyPatch):
    def fail(text: str):
        raise AssertionError("sentence model should not be used")

    monkeypatch.setattr(tokenize, "sentence_ends", fail)

    # -- neither when the option is off nor when there is nothing to split --
    assert len(chunk_elements([NarrativeText(PROSE)], max_characters=100)) > 1
    assert len(chunk_elements([NarrativeText("Fits.")], split_on_sentences=True)) == 1


# -- list numbers and unusual characters --------------------------------------------------------


@pytest.mark.parametrize("label", ["{}.", "3.{}.", "Section {}."])
def test_a_list_number_stays_with_its_item(label: str):
    items = [
        f"{label.format(i)} The supplier shall deliver the {noun} to the address in the order."
        for i, noun in enumerate(["goods", "spare parts", "manuals", "tools"] * 6, start=1)
    ]

    chunks = _texts(
        chunk_elements([Text(" ".join(items))], max_characters=200, split_on_sentences=True)
    )

    assert len(chunks) > 5
    assert " ".join(chunks) == " ".join(items)
    # -- every chunk begins with the number of an item and ends with the end of one --
    assert all(any(c.startswith(item) for item in items) for c in chunks)


@pytest.mark.parametrize(
    ("label", "closer"),
    [
        ("{}.", ","),
        ("{}.", "; and"),
        ("{}.", ""),
        ("SECTION {}.", "."),
        ("Clause {}.", "."),
        ("ARTICLE {}.", "."),
    ],
)
def test_a_list_number_stays_with_its_item_in_other_shapes(label: str, closer: str):
    items = [
        f"{label.format(i)} The supplier shall deliver the {noun} to the address{closer}"
        for i, noun in enumerate(["goods", "spare parts", "manuals", "tools"] * 6, start=1)
    ]
    text = " ".join(items)
    bare_label = re.compile(r"(?:^|\s)(?:SECTION |Clause |ARTICLE )?\d+\.\Z")

    def label_splits(split_on_sentences: bool) -> int:
        chunks = _texts(
            chunk_elements([Text(text)], max_characters=200, split_on_sentences=split_on_sentences)
        )
        assert " ".join(chunks) == text
        return sum(1 for c in chunks if bare_label.search(c))

    # -- a chunk ends with a bare label no more often than when splitting between words --
    assert label_splits(True) <= label_splits(False)


def test_a_long_item_is_not_split_from_its_heading():
    text = "Clause 12. The supplier shall " + "deliver the goods and " * 12 + "insure them."

    chunks = _texts(chunk_elements([Text(text)], max_characters=100, split_on_sentences=True))

    assert chunks[0] != "Clause 12."
    assert chunks[0].startswith("Clause 12. The supplier")
    assert " ".join(chunks) == text


def test_a_number_after_an_abbreviation_stays_with_it():
    text = "The payment is for Invoice No. 4471. Please settle it soon. " * 4

    chunks = _texts(chunk_elements([Text(text)], max_characters=70, split_on_sentences=True))

    assert all(c.endswith("No. 4471.") or c.endswith("soon.") for c in chunks)
    assert " ".join(chunks) == text.strip()


def test_it_accepts_a_lone_surrogate():
    text = "One is here. \ud800 two is here. " * 8

    chunks = _texts(chunk_elements([Text(text)], max_characters=60, split_on_sentences=True))

    assert len(chunks) > 1
    assert " ".join(chunks) == text.strip()


# -- limits and fallback -------------------------------------------------------------------------


@pytest.mark.parametrize("max_characters", [70, 100, 130, 200])
def test_chunks_are_whole_sentences_and_no_text_is_lost(max_characters: int):
    chunks = _texts(
        chunk_elements(
            [NarrativeText(PROSE)], max_characters=max_characters, split_on_sentences=True
        )
    )

    assert all(len(t) <= max_characters for t in chunks)
    assert all(_ends_sentence(t) for t in chunks)
    assert " ".join(chunks) == PROSE


def test_it_fills_the_window_with_as_many_sentences_as_fit():
    text = "One is here. Two is here. Three is here. Four is here."

    chunks = _texts(chunk_elements([Text(text)], max_characters=26, split_on_sentences=True))

    # -- the second sentence ends one character before the limit --
    assert chunks == ["One is here. Two is here.", "Three is here.", "Four is here."]


def test_a_sentence_ending_exactly_at_the_limit_is_kept_whole():
    text = "One is here. Two is here. Three is here."

    chunks = _texts(chunk_elements([Text(text)], max_characters=25, split_on_sentences=True))

    assert chunks == ["One is here. Two is here.", "Three is here."]


def test_a_sentence_too_long_for_a_chunk_is_split_between_words():
    long_sentence = "This sentence " + "goes on and on " * 10 + "until it stops."
    text = f"Short one. {long_sentence} Last one."

    chunks = _texts(chunk_elements([Text(text)], max_characters=60, split_on_sentences=True))

    assert chunks[0] == "Short one."
    assert all(len(t) <= 60 for t in chunks)
    assert " ".join(chunks) == text


def test_text_without_sentences_is_split_as_it_is_without_the_option():
    text = "alpha beta gamma delta " * 40

    assert _texts(
        chunk_elements([Text(text)], max_characters=100, split_on_sentences=True)
    ) == _texts(chunk_elements([Text(text)], max_characters=100))


# -- overlap -------------------------------------------------------------------------------------


@pytest.mark.parametrize("overlap", [1, 2, 20, 60])
def test_it_applies_overlap_and_still_ends_chunks_on_a_sentence(overlap: int):
    chunks = _texts(
        chunk_elements(
            [NarrativeText(PROSE)], max_characters=140, overlap=overlap, split_on_sentences=True
        )
    )

    assert len(chunks) > 2
    assert all(len(t) <= 140 for t in chunks)
    assert all(_ends_sentence(t) for t in chunks)
    for previous, current in zip(chunks, chunks[1:]):
        tail = previous[-(overlap - 1) :].lstrip() if overlap > 1 else ""
        assert current.startswith(tail)
        # -- what follows the overlap continues exactly where the previous chunk stopped --
        assert f"{previous} {current[len(tail) :].lstrip()}" in PROSE


def test_a_carried_prefix_is_never_emitted_as_a_chunk_by_itself():
    long_sentence = "word " * 30 + "end."
    elements = [Text("First element is here."), Text(long_sentence)]

    chunks = _texts(
        chunk_elements(
            elements, max_characters=60, overlap=20, overlap_all=True, split_on_sentences=True
        )
    )

    assert chunks[0] == "First element is here."
    assert "word" in chunks[1]


# -- tokens --------------------------------------------------------------------------------------


@pytest.mark.parametrize("overlap", [0, 4])
def test_it_respects_sentences_when_chunking_by_tokens(word_token_counter_: Mock, overlap: int):
    # -- one token per word --
    chunks = _texts(
        chunk_elements(
            [NarrativeText(PROSE)],
            max_tokens=20,
            tokenizer="cl100k_base",
            overlap=overlap,
            split_on_sentences=True,
        )
    )

    assert len(chunks) > 2
    assert all(len(t.split()) <= 20 for t in chunks)
    assert all(_ends_sentence(t) for t in chunks)
    # -- removing the overlap leaves the original text --
    assert " ".join([chunks[0], *(" ".join(t.split()[overlap:]) for t in chunks[1:])]) == PROSE


def test_a_sentence_with_too_many_tokens_is_split_between_words(word_token_counter_: Mock):
    text = "Short one. " + "word " * 25 + "end. Last one."

    chunks = _texts(
        chunk_elements(
            [Text(text)], max_tokens=10, tokenizer="cl100k_base", split_on_sentences=True
        )
    )

    assert chunks[0] == "Short one."
    assert all(len(t.split()) <= 10 for t in chunks)
    assert " ".join(chunks) == text


@pytest.mark.parametrize("max_tokens", [20, 32])
@pytest.mark.parametrize("overlap", [0, 4])
def test_it_respects_sentences_and_token_limits_with_a_real_tokenizer(
    max_tokens: int, overlap: int
):
    tiktoken = pytest.importorskip("tiktoken")
    encoder = tiktoken.get_encoding("cl100k_base")

    chunks = _texts(
        chunk_elements(
            [NarrativeText(PROSE)],
            max_tokens=max_tokens,
            tokenizer="cl100k_base",
            overlap=overlap,
            split_on_sentences=True,
        )
    )

    assert len(chunks) > 1
    assert all(len(encoder.encode(c)) <= max_tokens for c in chunks)
    # -- each chunk ends with a whole sentence and the split moves forward every time --
    sentences = [*SENTENCES, 'The board said "we expect it to."']
    sentence_ends = sorted(PROSE.index(s) + len(s) for s in sentences)
    ends = [PROSE.index(c) + len(c) for c in chunks]
    assert set(ends) <= set(sentence_ends)
    assert ends == sorted(set(ends))
    assert ends[-1] == len(PROSE)
    # -- no text is skipped, and only the overlap is repeated --
    starts = [PROSE.index(c) for c in chunks]
    assert starts[0] == 0
    for end, start in zip(ends, starts[1:]):
        if overlap:
            assert start < end
            # -- trimming the leading space of the overlap can add a token --
            assert len(encoder.encode(PROSE[start:end])) <= overlap + 1
        else:
            assert start == end + 1
    # -- the next sentence is left out only when it doesn't fit --
    for start, end in zip(starts, ends[:-1]):
        next_end = sentence_ends[sentence_ends.index(end) + 1]
        assert len(encoder.encode(PROSE[start:next_end])) > max_tokens


# -- content the option doesn't apply to ---------------------------------------------------------


@pytest.mark.parametrize(
    "element",
    [
        Table("Mr. Lee owes. Total is due. " * 10),
        CodeSnippet("# Load it. Then save it.\nx = load()\n" * 10),
    ],
)
def test_tables_and_code_are_split_as_they_are_without_the_option(element: Element):
    assert _texts(chunk_elements([element], max_characters=80, split_on_sentences=True)) == _texts(
        chunk_elements([element], max_characters=80)
    )


# -- languages -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "今天天气很好。我们去公园散步。你想一起来吗？",
            ["今天天气很好。", "我们去公园散步。", "你想一起来吗？"],
        ),
        ("यह पहला वाक्य है। यह दूसरा है।", ["यह पहला वाक्य है।", "यह दूसरा है।"]),
        ("¿Cómo estás hoy? El Sr. García llegó.", ["¿Cómo estás hoy?", "El Sr. García llegó."]),
    ],
)
def test_it_finds_sentences_in_other_languages(text: str, expected: list[str]):
    longest = max(len(t) for t in expected)

    chunks = _texts(chunk_elements([Text(text)], max_characters=longest, split_on_sentences=True))

    assert chunks == expected


def test_overlap_does_not_add_a_space_between_sentences_that_have_none():
    text = "今天天气很好。我们去公园散步。你想一起来吗？"

    chunks = _texts(
        chunk_elements([Text(text)], max_characters=12, overlap=4, split_on_sentences=True)
    )

    assert chunks[1] == "很好。我们去公园散步。"


# -- amount of work ------------------------------------------------------------------------------


def test_the_text_examined_for_a_split_does_not_grow_with_the_text_that_follows(
    monkeypatch: pytest.MonkeyPatch,
):
    examined: list[int] = []
    sentence_ends = tokenize.sentence_ends

    def spy(text: str) -> list[int]:
        examined.append(len(text))
        return sentence_ends(text)

    monkeypatch.setattr(tokenize, "sentence_ends", spy)
    split = _TextSplitter(ChunkingOptions(max_characters=500), split_on_sentences=True)

    fragment, _ = split(f"{PROSE} " * 1_000)

    assert _ends_sentence(fragment)
    assert examined == [SENTENCE_BLOCK_CHARS + SENTENCE_LOOKAHEAD_CHARS]


VARIED_SENTENCES = [
    *SENTENCES,
    "Revenue in the U.K. fell by approx. 2% in Q3.",
    "The plan has three steps: 1. collect the data, 2. clean it, 3. report.",
    "Section 5. covers payment, and Invoice No. 4471. is due in Jan. 2027.",
    "Why did it happen?",
    "This sentence is long because it keeps going with words that carry no punctuation at all "
    "for a good while before it finally comes to an end.",
    "Wow!",
]


def _varied_text(n_chars: int) -> str:
    sentences: list[str] = []
    i = 0
    while sum(len(t) + 1 for t in sentences) < n_chars:
        sentences.append(VARIED_SENTENCES[i % len(VARIED_SENTENCES)])
        i += 1
    return " ".join(sentences)


@pytest.mark.parametrize(
    ("limits", "overlap"),
    [
        ({"max_characters": 25}, 0),
        ({"max_characters": 25}, 6),
        ({"max_characters": 500}, 0),
        ({"max_characters": 500}, 40),
        ({"max_tokens": 8, "tokenizer": "cl100k_base"}, 0),
        ({"max_tokens": 120, "tokenizer": "cl100k_base"}, 10),
    ],
)
def test_the_sentence_model_examines_each_part_of_a_long_element_about_once(
    monkeypatch: pytest.MonkeyPatch, limits: dict[str, Any], overlap: int
):
    if "tokenizer" in limits:
        tiktoken = pytest.importorskip("tiktoken")
        encoder = tiktoken.get_encoding("cl100k_base")

        def size(text: str) -> int:
            return len(encoder.encode(text))

        limit = limits["max_tokens"]
    else:
        size, limit = len, limits["max_characters"]
    text = _varied_text(30_000)
    examined: list[int] = []
    sentence_ends = tokenize.sentence_ends

    def spy(window: str) -> list[int]:
        examined.append(len(window))
        return sentence_ends(window)

    monkeypatch.setattr(tokenize, "sentence_ends", spy)

    chunks = _texts(
        chunk_elements([Text(text)], overlap=overlap, split_on_sentences=True, **limits)
    )

    # -- the model is run once per block, never once per chunk --
    n_blocks = len(text) // SENTENCE_BLOCK_CHARS + 1
    assert len(chunks) > n_blocks
    assert len(examined) <= n_blocks
    per_block = SENTENCE_BLOCK_CHARS + SENTENCE_BLOCK_CONTEXT_CHARS + SENTENCE_LOOKAHEAD_CHARS
    assert sum(examined) <= n_blocks * per_block
    # -- size limits hold and the chunks move forward through the text, losing nothing --
    assert all(size(c) <= limit for c in chunks)
    position = 0
    for piece in chunks:
        if overlap and position:
            # -- skip the overlap repeated from the previous chunk --
            body_start = next(
                (i for i in range(len(piece) + 1) if text.startswith(piece[i:].lstrip(), position)),
                None,
            )
            assert body_start is not None
            body = piece[body_start:].lstrip()
        else:
            body = piece
        assert text.startswith(body, position)
        position += len(body)
        position += len(text) - position - len(text[position:].lstrip())
    assert position == len(text)


@pytest.mark.parametrize(
    ("max_characters", "overlap", "n_chars"),
    [(1_000, 200, 60_000), (12_000, 5_000, 120_000)],
)
def test_it_maps_each_remainder_onto_the_element_text_without_searching(
    monkeypatch: pytest.MonkeyPatch, max_characters: int, overlap: int, n_chars: int
):
    # -- sentences separated by newlines: the overlap tail is joined to the rest with a space --
    text = _varied_text(n_chars).replace(". ", ".\n")
    examined: list[int] = []
    sentence_ends = tokenize.sentence_ends

    def spy(window: str) -> list[int]:
        examined.append(len(window))
        return sentence_ends(window)

    monkeypatch.setattr(tokenize, "sentence_ends", spy)
    # -- the splitter is driven directly, so the newlines reach it --
    split = _TextSplitter(
        ChunkingOptions(max_characters=max_characters, overlap=overlap), split_on_sentences=True
    )
    chunks: list[str] = []
    offsets: list[int] = []
    s = text
    while s:
        fragment, s = split(s)
        chunks.append(fragment)
        if s:
            # -- the remainder is mapped, so the cached sentence ends are kept for the next call --
            assert split._last_remainder is s
            assert split._text is text
            # -- and mapped correctly: an overlap tail, then the element text from `_offset` on --
            assert s[split._unmapped :] == text[split._offset :]
            assert split._unmapped <= overlap
            offsets.append(split._offset)

    # -- each remainder starts further into the text than the one before --
    assert all(b > a for a, b in itertools.pairwise(offsets))
    n_blocks = len(text) // SENTENCE_BLOCK_CHARS + 1
    assert len(chunks) > 10
    assert len(examined) <= n_blocks
    assert all(len(c) <= max_characters for c in chunks)
    assert sum(_ends_sentence(c) for c in chunks) >= len(chunks) - 1


def test_it_looks_further_back_only_when_the_last_sentence_is_long(monkeypatch: pytest.MonkeyPatch):
    opts = ChunkingOptions(max_characters=10_000)
    split = _TextSplitter(opts, split_on_sentences=True)

    fragment, remainder = split("Short one. " + "word " * 4_000)
    assert fragment == "Short one."
    assert remainder.startswith("word word")

    # -- but not without limit --
    opts = ChunkingOptions(max_characters=4 * SENTENCE_LOOKBACK_MAX_CHARS)
    split = _TextSplitter(opts, split_on_sentences=True)
    fragment, _ = split("Short one. " + "word " * SENTENCE_LOOKBACK_MAX_CHARS)
    assert len(fragment) > 3 * SENTENCE_LOOKBACK_MAX_CHARS
