"""Links kept in the metadata of chunks split from an oversized text element."""

from __future__ import annotations

import pytest

from unstructured.chunking import base
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import CodeSnippet, ElementMetadata, NarrativeText
from unstructured.partition.html import partition_html


def _links(chunks):
    return [
        list(zip(c.metadata.link_texts or [], c.metadata.link_urls or [], strict=True))
        for c in chunks
    ]


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
def test_html_links_stay_with_the_chunk_that_contains_them(chunker):
    elements = partition_html(
        text=(
            "<p>Plain opening words that hold no link."
            " See <a href='https://ex.com/refund'>refund terms</a> before you order."
            " Then read <a href='https://ex.com/ship'>shipping terms</a> as well.</p>"
        )
    )
    assert len(elements) == 1

    chunks = chunker(elements, max_characters=45)

    assert [c.text for c in chunks] == [
        "Plain opening words that hold no link. See",
        "refund terms before you order. Then read",
        "shipping terms as well.",
    ]
    assert _links(chunks) == [
        [],
        [("refund terms", "https://ex.com/refund")],
        [("shipping terms", "https://ex.com/ship")],
    ]
    assert chunks[0].metadata.link_texts is None
    assert chunks[0].metadata.link_urls is None
    # -- the source element is unchanged --
    assert elements[0].metadata.link_urls == ["https://ex.com/refund", "https://ex.com/ship"]


def test_start_indexes_distinguish_links_with_the_same_text():
    text = "Click here for the guide. Or click here for the form."
    element = NarrativeText(
        text,
        metadata=ElementMetadata(
            link_texts=["here", "here"],
            link_urls=["guide", "form"],
            link_start_indexes=[text.index("here"), text.rindex("here")],
        ),
    )

    chunks = chunk_elements([element], max_characters=28)

    assert [c.text for c in chunks] == ["Click here for the guide. Or", "click here for the form."]
    assert _links(chunks) == [[("here", "guide")], [("here", "form")]]


def test_links_with_the_same_text_and_no_start_indexes_are_all_kept():
    element = NarrativeText(
        "Click here for the guide. Or click here for the form.",
        metadata=ElementMetadata(link_texts=["here", "here"], link_urls=["guide", "form"]),
    )

    chunks = chunk_elements([element], max_characters=28)

    assert _links(chunks) == [[("here", "guide"), ("here", "form")]] * 2


@pytest.mark.parametrize("starts", [[9], None])
def test_link_crossing_a_split_is_kept_on_both_sides(starts):
    element = NarrativeText(
        "Read our refund terms now and then",
        metadata=ElementMetadata(
            link_texts=["refund terms"], link_urls=["refund"], link_start_indexes=starts
        ),
    )

    chunks = chunk_elements([element], max_characters=15)

    assert [c.text for c in chunks] == ["Read our refund", "terms now and", "then"]
    assert _links(chunks) == [[("refund terms", "refund")], [("refund terms", "refund")], []]


@pytest.mark.parametrize("starts", [[9], None])
def test_link_repeated_in_overlap_is_kept_in_both_chunks(starts):
    element = NarrativeText(
        "Read the terms before you place any order",
        metadata=ElementMetadata(
            link_texts=["terms"], link_urls=["terms"], link_start_indexes=starts
        ),
    )

    chunks = chunk_elements([element], max_characters=16, overlap=6)

    assert "terms" in chunks[0].text
    assert "terms" in chunks[1].text
    assert _links(chunks) == [[("terms", "terms")] if "terms" in c.text else [] for c in chunks]
    assert _links(chunks)[-1] == []


def test_links_are_located_after_an_overlap_prefix():
    elements = [
        NarrativeText("Opening words end with terms"),
        NarrativeText(
            "Nothing linked in the first part, then terms",
            metadata=ElementMetadata(
                link_texts=["terms"], link_urls=["terms"], link_start_indexes=[39]
            ),
        ),
    ]

    chunks = chunk_elements(elements, max_characters=30, overlap=6, overlap_all=True)

    # -- "terms" is also in the overlap prefix, but there it is not a link --
    assert chunks[1].text.startswith("terms\n\nNothing")
    assert _links(chunks)[1] == []
    assert _links(chunks)[-1] == [("terms", "terms")]


def test_link_that_cannot_be_located_is_kept_in_every_chunk():
    element = NarrativeText(
        "alpha bravo charlie delta echo foxtrot",
        metadata=ElementMetadata(link_texts=["not in the text"], link_urls=["url"]),
    )

    chunks = chunk_elements([element], max_characters=14)

    assert len(chunks) > 1
    assert _links(chunks) == [[("not in the text", "url")]] * len(chunks)


def test_links_survive_whitespace_normalization():
    text = "Some  opening   words here.\nThen the  refund\nterms and more words"
    element = NarrativeText(
        text,
        metadata=ElementMetadata(
            link_texts=["refund\nterms"],
            link_urls=["refund"],
            link_start_indexes=[text.index("refund")],
        ),
    )

    chunks = chunk_elements([element], max_characters=30)

    assert _links(chunks) == [
        [("refund\nterms", "refund")] if "refund terms" in c.text else [] for c in chunks
    ]
    assert sum(map(bool, _links(chunks))) == 1


def test_repeated_link_text_is_searched_for_once_per_chunk(monkeypatch):
    n = 2000
    element = NarrativeText(
        " ".join(["read more here"] * n),
        metadata=ElementMetadata(link_texts=["here"] * n, link_urls=[f"u{i}" for i in range(n)]),
    )
    searches = _count_link_searches(monkeypatch)

    chunks = chunk_elements([element], max_characters=500)

    assert len(chunks) > 50
    # -- one search to locate the text in the element, then one for each chunk --
    assert len(searches) == len(chunks) + 1


def test_search_for_distinct_link_texts_is_bounded(monkeypatch):
    words = [f"word{i:04d}" for i in range(2000)]
    element = NarrativeText(
        " ".join(words), metadata=ElementMetadata(link_texts=words, link_urls=words)
    )
    searches = _count_link_searches(monkeypatch)

    chunks = chunk_elements([element], max_characters=500)

    assert len(searches) == len(words) * (len(chunks) + 1)
    assert sum(len(links) for links in _links(chunks)) == len(words)

    # -- links are kept, not searched for, once the limit is reached --
    searches.clear()
    monkeypatch.setattr(base, "LINK_SEARCH_MAX_CHARS", 100_000)

    chunks = chunk_elements([element], max_characters=500)

    assert 0 < len(searches) <= 100_000 // base.LINK_SEARCH_MIN_CHARS
    assert all(c.metadata.link_urls == words for c in chunks)


def _count_link_searches(monkeypatch) -> list[str]:
    searches: list[str] = []
    find = base._LinkLocator._find

    def counting_find(self, label, start, end):
        searches.append(label)
        return find(self, label, start, end)

    monkeypatch.setattr(base._LinkLocator, "_find", counting_find)
    return searches


@pytest.mark.parametrize("starts", [[0], None])
def test_link_is_kept_when_a_dropped_overlap_prefix_matches_the_text(starts):
    elements = [
        NarrativeText("zzz aaa"),
        NarrativeText(
            "aaa bbb",
            metadata=ElementMetadata(
                link_texts=["aaa"], link_urls=["a"], link_start_indexes=starts
            ),
        ),
    ]

    chunks = chunk_elements(elements, max_characters=4, overlap=3, overlap_all=True)

    first = next(i for i, c in enumerate(chunks) if c.metadata.link_urls)
    assert chunks[first].text == "aaa"
    assert _links(chunks)[first] == [("aaa", "a")]
    assert _links(chunks)[-1] == []


def test_overlapping_occurrences_of_link_text_are_all_considered():
    element = NarrativeText(
        "banana", metadata=ElementMetadata(link_texts=["ana"], link_urls=["ana"])
    )

    chunks = chunk_elements([element], max_characters=4)

    assert [c.text for c in chunks] == ["bana", "na"]
    assert _links(chunks) == [[("ana", "ana")]] * 2


@pytest.mark.parametrize("has_starts", [True, False])
@pytest.mark.parametrize(
    "opts",
    [
        {"max_characters": 22, "overlap": 8},
        {"max_tokens": 8, "overlap": 3, "tokenizer": "cl100k_base"},
    ],
)
def test_links_are_located_in_code_when_overlap_replaces_line_breaks(opts, has_starts):
    text = "first = one\n    second = two\n\n\n    third = three\n    fourth = four"
    labels = ["one", "two", "three", "four"]
    element = CodeSnippet(
        text,
        metadata=ElementMetadata(
            link_texts=labels,
            link_urls=labels,
            link_start_indexes=[text.index(x) for x in labels] if has_starts else None,
        ),
    )

    chunks = chunk_elements([element], **opts)

    assert len(chunks) > 2
    # -- an overlap is followed by one space, so it is not always a substring of the source --
    assert any(c.text not in text for c in chunks)
    for chunk in chunks:
        assert (chunk.metadata.link_urls or []) == [x for x in labels if x in chunk.text]


@pytest.mark.parametrize("max_characters", range(5, 16))
@pytest.mark.parametrize("overlap", [0, 2, 4])
def test_every_character_of_a_chunk_is_located(max_characters, overlap):
    """Each character is a link, so a chunk must have the links its text spells out."""
    text = "abc\n    defghijkl\n\n    mn  op\n    q rstuvwxyz\nABCDE"
    chars = [(i, c) for i, c in enumerate(text) if not c.isspace()]
    element = CodeSnippet(
        text,
        metadata=ElementMetadata(
            link_texts=[c for _, c in chars],
            link_urls=[c for _, c in chars],
            link_start_indexes=[i for i, _ in chars],
        ),
    )

    chunks = chunk_elements([element], max_characters=max_characters, overlap=overlap)

    for chunk in chunks:
        assert "".join(chunk.metadata.link_urls or []) == "".join(chunk.text.split())


def test_link_metadata_of_unexpected_types_does_not_stop_chunking():
    text = "See alpha here, then bravo there, then charlie, and delta at the end"
    element = NarrativeText(
        text,
        metadata=ElementMetadata.from_dict(
            {
                "link_texts": ["alpha", "bravo", "charlie", 7, None, "delta"],
                "link_urls": ["a", "b", "c", "number", "null", "d"],
                "link_start_indexes": [
                    str(text.index("alpha")),
                    float(text.index("bravo")),
                    text.index("charlie"),
                    3,
                    None,
                    text.index("delta"),
                ],
            }
        ),
    )

    chunks = chunk_elements([element], max_characters=24)

    assert [c.text for c in chunks] == [
        "See alpha here, then",
        "bravo there, then",
        "charlie, and delta at",
        "the end",
    ]
    # -- a link without a usable start index is located by its text, and one without usable text --
    # -- is kept in every chunk --
    assert [c.metadata.link_urls for c in chunks] == [
        ["a", "number", "null"],
        ["b", "number", "null"],
        ["c", "number", "null", "d"],
        ["number", "null"],
    ]


@pytest.mark.parametrize("starts", [4, "4", {"0": 4}])
def test_link_start_indexes_that_are_not_a_list_are_ignored(starts):
    element = NarrativeText(
        "See alpha here, then nothing else",
        metadata=ElementMetadata.from_dict(
            {"link_texts": ["alpha"], "link_urls": ["a"], "link_start_indexes": starts}
        ),
    )

    chunks = chunk_elements([element], max_characters=20)

    assert [c.metadata.link_urls for c in chunks] == [["a"], None]
