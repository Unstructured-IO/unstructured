"""Link metadata on chunks split from a single table."""

import pytest

from unstructured.chunking.basic import chunk_elements
from unstructured.documents.elements import ElementMetadata, Table


def test_split_table_distinguishes_identical_labels_by_position():
    table = Table(
        text="  view plain view  ",
        metadata=ElementMetadata(
            link_texts=["view", "view"],
            link_urls=["first", "last"],
            link_start_indexes=[2, 13],
        ),
    )

    chunks = chunk_elements([table], max_characters=6)

    assert [chunk.text for chunk in chunks] == ["view", "plain", "view"]
    assert [chunk.metadata.link_urls for chunk in chunks] == [["first"], None, ["last"]]
    assert [chunk.metadata.link_texts for chunk in chunks] == [["view"], None, ["view"]]
    assert all(chunk.metadata.link_start_indexes is None for chunk in chunks)
    assert table.metadata.link_start_indexes == [2, 13]
    assert table.metadata.link_urls == ["first", "last"]
    assert chunks[0].metadata.orig_elements == [table]


def test_split_link_keeps_its_destination_on_both_sides_of_an_overlap():
    table = Table(
        text="abcdefghijkl",
        metadata=ElementMetadata(
            link_texts=["defgh"], link_urls=["target"], link_start_indexes=[3]
        ),
    )

    chunks = chunk_elements([table], max_characters=6, overlap=2, include_orig_elements=False)

    assert [chunk.text for chunk in chunks] == ["abcdef", "efghij", "ijkl"]
    assert [chunk.metadata.link_texts for chunk in chunks] == [["def"], ["efgh"], None]
    assert [chunk.metadata.link_urls for chunk in chunks] == [["target"], ["target"], None]


@pytest.mark.parametrize("repeat_headers", [False, True])
def test_html_table_chunks_only_repeat_links_in_repeated_headers(repeat_headers: bool):
    rows = ["Heading"] + [f"row {i} view" for i in range(12)]
    text = " ".join(rows)
    table = Table(
        text=text,
        metadata=ElementMetadata(
            text_as_html=(
                "<table><tr><th>Heading</th></tr>"
                + "".join(f"<tr><td>{row}</td></tr>" for row in rows[1:])
                + "</table>"
            ),
            link_texts=["Heading"] + ["view"] * 12,
            link_urls=["title"] + [str(i) for i in range(12)],
            link_start_indexes=[0] + [text.index(row) + len(row) - 4 for row in rows[1:]],
        ),
    )

    chunks = chunk_elements([table], max_characters=105, repeat_table_headers=repeat_headers)

    assert len(chunks) > 1
    for i, chunk in enumerate(chunks):
        expected = ["title"] if i == 0 or repeat_headers else []
        expected += [str(j) for j, row in enumerate(rows[1:]) if row in chunk.text]
        assert chunk.metadata.link_urls == expected
        assert chunk.metadata.link_start_indexes is None


@pytest.mark.parametrize("starts", [None, [0], [-1, 5], [0, 4], [5, 0]])
def test_incomplete_or_ambiguous_offsets_preserve_table_links(starts: list[int] | None):
    table = Table(
        text="view view",
        metadata=ElementMetadata(
            link_texts=["view", "view"], link_urls=["a", "b"], link_start_indexes=starts
        ),
    )

    first, last = chunk_elements([table], max_characters=5)

    assert first.metadata.link_urls == last.metadata.link_urls == ["a", "b"]
    assert first.metadata.link_urls is not last.metadata.link_urls


def test_repeated_header_does_not_repeat_links_from_the_caption():
    rows = [f"entry {i:03}" for i in range(40)]
    text = "Note Name " + " ".join(rows)
    table = Table(
        text=text,
        metadata=ElementMetadata(
            text_as_html=(
                "<table><caption>Note</caption><tr><th>Name</th></tr>"
                + "".join(f"<tr><td>{row}</td></tr>" for row in rows)
                + "</table>"
            ),
            link_texts=["Note", "Name", rows[-1]],
            link_urls=["caption", "header", "end"],
            link_start_indexes=[0, 5, text.index(rows[-1])],
        ),
    )

    chunks = chunk_elements([table], max_characters=115, repeat_table_headers=True)

    assert chunks[0].metadata.link_urls == ["caption", "header"]
    assert chunks[1].metadata.link_urls == ["header"]
    assert chunks[-1].metadata.link_urls == ["header", "end"]


def test_unsynchronized_html_preserves_links_instead_of_guessing_offsets():
    table = Table(
        text="view view",
        metadata=ElementMetadata(
            text_as_html="<table>" + "<tr><td>view</td></tr>" * 40 + "</table>",
            link_texts=["view", "view"],
            link_urls=["a", "b"],
            link_start_indexes=[0, 5],
        ),
    )

    chunks = chunk_elements([table], max_characters=70)

    assert len(chunks) > 1
    assert all(chunk.metadata.link_urls == ["a", "b"] for chunk in chunks)
