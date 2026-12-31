"""Links kept in the metadata of chunks split from an oversized text element."""

from __future__ import annotations

import pytest

from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import ElementMetadata, NarrativeText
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
