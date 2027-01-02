"""Test suite for the `unstructured.chunking.basic` module.

That module implements the baseline chunking strategy. The baseline strategy has all behaviors
shared by all chunking strategies and no extra rules like perserve section or page boundaries.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from lxml.html import fragment_fromstring

from test_unstructured.unit_utils import FixtureRequest, Mock, function_mock
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.dispatch import reconstruct_table_from_chunks
from unstructured.documents.elements import (
    CodeSnippet,
    CompositeElement,
    Element,
    ElementMetadata,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.partition.docx import partition_docx
from unstructured.partition.html import partition_html
from unstructured.staging.base import elements_from_json, elements_to_json


def test_it_chunks_a_document_when_basic_chunking_strategy_is_specified_on_partition_function():
    """Basic chunking can be combined with partitioning, exercising the decorator."""
    filename = "example-docs/handbook-1p.docx"

    chunks = partition_docx(filename, chunking_strategy="basic")

    assert chunks == [
        CompositeElement(
            "US Trustee Handbook\n\nCHAPTER 1\n\nINTRODUCTION\n\nCHAPTER 1 – INTRODUCTION"
            "\n\nA. PURPOSE"
        ),
        CompositeElement(
            "The United States Trustee appoints and supervises standing trustees and monitors and"
            " supervises cases under chapter 13 of title 11 of the United States Code. 28 U.S.C."
            " § 586(b). The Handbook, issued as part of our duties under 28 U.S.C. § 586,"
            " establishes or clarifies the position of the United States Trustee Program (Program)"
            " on the duties owed by a standing trustee to the debtors, creditors, other parties in"
            " interest, and the United States Trustee. The Handbook does not present a full and"
        ),
        CompositeElement(
            "complete statement of the law; it should not be used as a substitute for legal"
            " research and analysis. The standing trustee must be familiar with relevant"
            " provisions of the Bankruptcy Code, Federal Rules of Bankruptcy Procedure (Rules),"
            " any local bankruptcy rules, and case law. 11 U.S.C. § 321, 28 U.S.C. § 586,"
            " 28 C.F.R. § 58.6(a)(3). Standing trustees are encouraged to follow Practice Tips"
            " identified in this Handbook but these are not considered mandatory."
        ),
        CompositeElement(
            "Nothing in this Handbook should be construed to excuse the standing trustee from"
            " complying with all duties imposed by the Bankruptcy Code and Rules, local rules, and"
            " orders of the court. The standing trustee should notify the United States Trustee"
            " whenever the provision of the Handbook conflicts with the local rules or orders of"
            " the court. The standing trustee is accountable for all duties set forth in this"
            " Handbook, but need not personally perform any duty unless otherwise indicated. All"
        ),
        CompositeElement(
            "statutory references in this Handbook refer to the Bankruptcy Code, 11 U.S.C. § 101"
            " et seq., unless otherwise indicated."
        ),
        CompositeElement(
            "This Handbook does not create additional rights against the standing trustee or"
            " United States Trustee in favor of other parties.\n\nB. ROLE OF THE UNITED STATES"
            " TRUSTEE"
        ),
        CompositeElement(
            "The Bankruptcy Reform Act of 1978 removed the bankruptcy judge from the"
            " responsibilities for daytoday administration of cases. Debtors, creditors, and"
            " third parties with adverse interests to the trustee were concerned that the court,"
            " which previously appointed and supervised the trustee, would not impartially"
            " adjudicate their rights as adversaries of that trustee. To address these concerns,"
            " judicial and administrative functions within the bankruptcy system were bifurcated."
        ),
        CompositeElement(
            "Many administrative functions formerly performed by the court were placed within the"
            " Department of Justice through the creation of the Program. Among the administrative"
            " functions assigned to the United States Trustee were the appointment and supervision"
            " of chapter 13 trustees./ This Handbook is issued under the authority of the"
            " Program’s enabling statutes.\n\nC. STATUTORY DUTIES OF A STANDING TRUSTEE"
        ),
        CompositeElement(
            "The standing trustee has a fiduciary responsibility to the bankruptcy estate. The"
            " standing trustee is more than a mere disbursing agent. The standing trustee must"
            " be personally involved in the trustee operation. If the standing trustee is or"
            " becomes unable to perform the duties and responsibilities of a standing trustee,"
            " the standing trustee must immediately advise the United States Trustee."
            " 28 U.S.C. § 586(b), 28 C.F.R. § 58.4(b) referencing 28 C.F.R. § 58.3(b)."
        ),
        CompositeElement(
            "Although this Handbook is not intended to be a complete statutory reference, the"
            " standing trustee’s primary statutory duties are set forth in 11 U.S.C. § 1302, which"
            " incorporates by reference some of the duties of chapter 7 trustees found in"
            " 11 U.S.C. § 704. These duties include, but are not limited to, the"
            " following:\n\nCopyright"
        ),
    ]


def test_it_chunks_elements_when_the_user_already_has_them():
    elements = [
        Title("Introduction"),
        Text(
            # --------------------------------------------------------- 64 -v
            "Lorem ipsum dolor sit amet consectetur adipiscing elit. In rhoncus ipsum sed lectus"
            " porta volutpat.",
        ),
    ]

    chunks = chunk_elements(elements, max_characters=64)

    assert chunks == [
        CompositeElement("Introduction"),
        # -- splits on even word boundary, not mid-"rhoncus" --
        CompositeElement("Lorem ipsum dolor sit amet consectetur adipiscing elit. In"),
        CompositeElement("rhoncus ipsum sed lectus porta volutpat."),
    ]


def test_it_includes_original_elements_as_metadata_when_requested():
    element = Title("Introduction")
    element_2 = Text("Lorem ipsum dolor sit amet consectetur adipiscing elit.")
    element_3 = Text("In rhoncus ipsum sed lectus porta volutpat.")

    chunks = chunk_elements(
        [element, element_2, element_3], max_characters=70, include_orig_elements=True
    )

    assert len(chunks) == 2
    chunk = chunks[0]
    assert chunk == CompositeElement(
        "Introduction\n\nLorem ipsum dolor sit amet consectetur adipiscing elit."
    )
    assert chunk.metadata.orig_elements == [element, element_2]
    # --
    chunk = chunks[1]
    assert chunk == CompositeElement("In rhoncus ipsum sed lectus porta volutpat.")
    assert chunk.metadata.orig_elements == [element_3]


def test_it_repeats_table_headers_by_default_but_can_opt_out():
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
    table = Table(table_text, metadata=ElementMetadata(text_as_html=table_html))

    repeated_header_chunks = chunk_elements([table], max_characters=55)
    opt_out_chunks = chunk_elements([table], max_characters=55, repeat_table_headers=False)

    assert len(repeated_header_chunks) == 4
    assert all(isinstance(chunk, TableChunk) for chunk in repeated_header_chunks)
    assert [chunk.text for chunk in repeated_header_chunks] == [
        "Header A Header B Subhead A Subhead B Body 1 Alpha",
        "Header A Header B Subhead A Subhead B Body 2 Bravo",
        "Header A Header B Subhead A Subhead B Body 3 Charlie",
        "Header A Header B Subhead A Subhead B Body 4 Delta",
    ]
    assert [chunk.text for chunk in opt_out_chunks] == [
        "Header A Header B Subhead A Subhead B Body 1 Alpha",
        "Body 2 Bravo Body 3 Charlie Body 4 Delta",
    ]


_CHART_TH = '<tr><th><img src="chart.png" alt="Chart"/></th></tr>'
_LEGEND_TH = '<tr><th><img src="legend.png" alt="Legend"/></th></tr>'
_LOREM = " ".join(["Lorem ipsum dolor sit amet."] * 8)
_CHART = {"src": "chart.png", "alt": "Chart"}
_LEGEND = {"src": "legend.png", "alt": "Legend"}


@pytest.mark.parametrize(
    ("table_html", "max_characters", "expected_imgs"),
    [
        pytest.param(
            f"<table>{_CHART_TH}<tr><td>{_LOREM[:80]}</td></tr></table>",
            80,
            [_CHART],
            id="body-fits-in-first-chunk",
        ),
        pytest.param(
            f"<table>{_CHART_TH}<tr><td>{_LOREM[:200]}</td></tr></table>",
            80,
            [_CHART],
            id="body-spans-chunks",
        ),
        pytest.param(
            f"<table><thead>{_CHART_TH}{_LEGEND_TH}</thead><tr><td>{_LOREM[:200]}</td></tr></table>",
            80,
            [_CHART, _LEGEND],
            id="two-header-rows",
        ),
        pytest.param(
            f"<table>{_CHART_TH}"
            f'<tr><td rowspan="2">{"A" * 29}.</td><td>{"B" * 39}.</td></tr>'
            f"<tr><td>{'C' * 39}.</td></tr>"
            "</table>",
            100,
            [_CHART],
            id="oversized-rowspan-group",
        ),
        pytest.param(
            '<table><tr><th rowspan="2"><img src="chart.png" alt="Chart"/></th></tr>'
            f"<tr><td>{_LOREM[:120]}</td></tr></table>",
            80,
            [_CHART],
            id="header-spanning-into-oversized-body-row",
        ),
    ],
)
def test_it_keeps_an_image_only_table_header_when_a_split_table_is_reconstructed(
    table_html: str, max_characters: int, expected_imgs: list[dict[str, str]]
):
    table_text = " ".join(fragment_fromstring(table_html).itertext())
    table = Table(table_text, metadata=ElementMetadata(text_as_html=table_html))

    chunks = chunk_elements([table], max_characters=max_characters)
    [reconstructed] = reconstruct_table_from_chunks(chunks)

    assert all(chunk.text.strip() for chunk in chunks)
    assert chunks[0].metadata.num_carried_over_header_rows == 0
    assert reconstructed.metadata.text_as_html is not None
    imgs = fragment_fromstring(reconstructed.metadata.text_as_html).xpath(".//img")
    assert [dict(img.attrib) for img in imgs] == expected_imgs


def test_it_keeps_each_text_less_header_row_once_when_they_span_more_than_one_fragment():
    # -- with this many header rows, the row separators alone fill the window, so the header rows
    # -- are flushed in more than one fragment --
    header_rows = "".join(f'<tr><th><img src="h{i}.png"/></th></tr>' for i in range(52))
    table_html = (
        f"<table><thead>{header_rows}</thead>"
        "<tr><td>Lorem ipsum dolor sit amet, consectetur.</td></tr>"
        "<tr><td>Sed do eiusmod tempor incididunt ut labore.</td></tr>"
        "</table>"
    )
    table_text = " ".join(fragment_fromstring(table_html).itertext())
    table = Table(table_text, metadata=ElementMetadata(text_as_html=table_html))

    chunks = chunk_elements([table], max_characters=50)
    [reconstructed] = reconstruct_table_from_chunks(chunks)

    assert all(chunk.text.strip() for chunk in chunks)
    assert reconstructed.metadata.text_as_html is not None
    rows = fragment_fromstring(reconstructed.metadata.text_as_html).xpath(".//tr")
    assert len(rows) == 54
    assert len(fragment_fromstring(reconstructed.metadata.text_as_html).xpath(".//img")) == 52


def test_it_chunks_the_table_text_when_the_table_html_has_no_text():
    table_html = "<table>" + "<tr><td></td><td></td></tr>" * 20 + "</table>"
    table = Table("Quarterly revenue by region", metadata=ElementMetadata(text_as_html=table_html))

    chunks = chunk_elements([table], max_characters=80)

    assert [chunk.text for chunk in chunks] == ["Quarterly revenue by region"]


def _chunk_links(chunk: Element) -> list[tuple[str, str]]:
    """(text, url) of each link of `chunk`, after checking each is where the chunk says it is."""
    metadata = chunk.metadata
    starts, texts = metadata.link_start_indexes or [], metadata.link_texts or []
    assert [chunk.text[start : start + len(text)] for start, text in zip(starts, texts)] == texts
    return list(zip(texts, metadata.link_urls or [], strict=True))


@pytest.mark.parametrize("include_orig_elements", [False, True])
def test_it_gives_each_chunk_of_a_split_html_table_only_its_own_links(include_orig_elements: bool):
    url = "https://example.com/" + "q" * 200
    rows = "".join(
        f'<tr><td>row {i}</td><td><a href="{url}/{i}">view</a></td></tr>' for i in range(1000)
    )
    (table,) = partition_html(text=f"<table>{rows}</table>")

    chunks = chunk_elements(
        [table], max_characters=200, include_orig_elements=include_orig_elements
    )

    assert len(chunks) > 50
    for chunk in chunks:
        row_numbers = re.findall(r"row (\d+)", chunk.text)
        assert _chunk_links(chunk) == [("view", f"{url}/{n}") for n in row_numbers]
    # -- all chunks together have each link once, however many rows and chunks there are --
    assert sum(len(chunk.metadata.link_urls or []) for chunk in chunks) == 1000


def test_it_gives_repeated_headers_and_row_spanning_cells_their_links_in_each_chunk():
    rows = [f'<td><a href="/{i}">view</a> {i}</td>' for i in range(40)]
    (table,) = partition_html(
        text=(
            '<table><caption><a href="/caption">view</a></caption>'
            '<thead><tr><th><a href="/group">view</a></th><th>Item</th></tr></thead>'
            f'<tr><td rowspan="40"><a href="/span">view</a></td>{"</tr><tr>".join(rows)}</tr>'
            "</table>"
        )
    )

    chunks = chunk_elements([table], max_characters=60)
    [reconstructed] = reconstruct_table_from_chunks(chunks)

    assert len(chunks) > 2
    assert [url for _, url in _chunk_links(chunks[0])] == ["/caption", "/group"]
    for chunk in chunks[1:]:
        own = [f"/{n}" for n in re.findall(r"view (\d+)", chunk.text)]
        assert own
        assert [url for _, url in _chunk_links(chunk)] == ["/group", "/span", *own]
    urls = [url for _, url in _chunk_links(reconstructed)]
    assert urls[:3] == ["/caption", "/group", "/span"]
    assert urls.count("/group") == 1
    assert [url for url in urls if url[1:].isdigit()] == [f"/{i}" for i in range(40)]


def test_it_keeps_a_link_on_both_sides_of_a_split_and_reconstructs_it_once():
    (table,) = partition_html(
        text=(
            f'<table><tr><td><a href="/long">{"lorem ipsum " * 10}</a></td></tr>'
            '<tr><td><a href="/last">view</a></td></tr></table>'
        )
    )

    chunks = chunk_elements([table], max_characters=100)
    [reconstructed] = reconstruct_table_from_chunks(chunks)

    assert len(chunks) > 1
    urls = [url for chunk in chunks for _, url in _chunk_links(chunk)]
    assert urls.count("/long") > 1
    assert urls[-1] == "/last"
    assert _chunk_links(reconstructed) == list(
        zip(table.metadata.link_texts, table.metadata.link_urls)
    )


@pytest.mark.parametrize(
    "cells",
    [
        # -- separate links with the same URL, in chunks that end and start with a link --
        ["Alpha", "Beta", "Gamma"],
        ["Alpha", "Alpha", "Alpha"],
        # -- one link that is split, also into parts with the same text --
        ["lorem ipsum dolor sit"],
        ["lorem lorem lorem"],
        # -- both, where the last part of a split link is next to another link --
        ["lorem ipsum dolor sit", "Alpha", "Beta"],
        ["Alpha", "lorem ipsum dolor sit", "Beta"],
    ],
)
def test_it_reconstructs_split_links_and_separate_links_with_the_same_url(cells: list[str]):
    rows = "".join(f'<tr><td><a href="/item">{cell}</a></td></tr>' for cell in cells)
    (table,) = partition_html(text=f"<table>{rows}</table>")

    chunks = chunk_elements([table], max_characters=6)
    from_json = elements_from_json(text=elements_to_json(chunks))

    assert len(chunks) > 1
    for table_chunks in (chunks, from_json):
        [reconstructed] = reconstruct_table_from_chunks(table_chunks)
        assert _chunk_links(reconstructed) == [(cell, "/item") for cell in cells]
        assert reconstructed.metadata.continued_link_index is None


def test_it_gives_only_their_own_links_to_the_chunks_of_a_table_chunk():
    rows = "".join(f'<tr><td><a href="/{i}">view</a> {i}</td></tr>' for i in range(40))
    chunks = chunk_elements(partition_html(text=f"<table>{rows}</table>"), max_characters=200)

    smaller_chunks = chunk_elements(chunks, max_characters=60)

    assert len(smaller_chunks) > len(chunks) > 1
    for chunk in smaller_chunks:
        assert chunk.metadata.link_urls == [f"/{n}" for n in re.findall(r"view (\d+)", chunk.text)]


@pytest.mark.parametrize(
    ("field", "value", "expected_links"),
    [
        ("link_start_indexes", None, [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [], [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [0], [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [0, None], [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [0, "5"], [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [-1, 5], [("view", "/2"), ("view", "/3")]),
        ("link_start_indexes", [0, 500], [("view", "/2"), ("view", "/3")]),
        # -- a URL without a text is kept, a text without a URL isn't a link --
        ("link_texts", ["view"], [("view", "/2"), ("", "/3")]),
        ("link_texts", None, [("", "/2"), ("", "/3")]),
        ("link_urls", ["/2"], [("view", "/2")]),
    ],
)
def test_it_keeps_all_links_when_a_saved_chunk_has_unusable_link_positions(
    field: str, value: Any, expected_links: list[tuple[str, str]]
):
    table = Table(
        "view one view view view two",
        metadata=ElementMetadata(
            link_texts=["view"] * 4,
            link_urls=["/1", "/2", "/3", "/4"],
            link_start_indexes=[0, 9, 14, 19],
        ),
    )
    saved_chunks = json.loads(elements_to_json(chunk_elements([table], max_characters=9)))
    assert [chunk["metadata"]["link_urls"] for chunk in saved_chunks] == [
        ["/1"],
        ["/2", "/3"],
        ["/4"],
    ]
    saved_chunks[1]["metadata"][field] = value

    [reconstructed] = reconstruct_table_from_chunks(
        elements_from_json(text=json.dumps(saved_chunks))
    )

    metadata = reconstructed.metadata
    assert metadata.link_start_indexes is None
    assert metadata.link_texts is not None
    assert metadata.link_urls is not None
    assert list(zip(metadata.link_texts, metadata.link_urls, strict=True)) == [
        ("view", "/1"),
        *expected_links,
        ("view", "/4"),
    ]


@pytest.mark.parametrize("starts", [[5, 0], [0, 3], [0], [0, None], [0, "5"]])
def test_it_keeps_all_links_of_a_split_table_when_their_offsets_are_wrong(starts: list[Any]):
    table = Table(
        "view view",
        metadata=ElementMetadata(
            link_texts=["view", "view"], link_urls=["/1", "/2"], link_start_indexes=starts
        ),
    )

    chunks = chunk_elements([table], max_characters=5)
    [reconstructed] = reconstruct_table_from_chunks(chunks)

    assert [chunk.metadata.link_urls for chunk in chunks] == [["/1", "/2"], ["/1", "/2"]]
    assert reconstructed.metadata.link_urls == ["/1", "/2"]


def test_it_keeps_the_links_of_a_split_table_that_has_no_link_offsets():
    table = Table(
        "first second third",
        metadata=ElementMetadata(link_texts=["first", "third"], link_urls=["/1", "/3"]),
    )

    chunks = chunk_elements([table], max_characters=7, include_orig_elements=False)

    assert [chunk.text for chunk in chunks] == ["first", "second", "third"]
    assert all(chunk.metadata.link_urls == ["/1", "/3"] for chunk in chunks)


@pytest.mark.parametrize(
    ("url_length", "expect_orig_elements"),
    # -- the limit of 1,000,000 characters applies to the table, here ten links and little text --
    [(20, True), (120_000, False)],
)
def test_it_counts_link_urls_when_deciding_whether_to_repeat_a_split_table_in_orig_elements(
    url_length: int, expect_orig_elements: bool
):
    rows = "".join(
        f'<tr><td>row {i}</td><td><a href="/{i}?{"q" * url_length}">view</a></td></tr>'
        for i in range(10)
    )
    (table,) = partition_html(text=f"<table>{rows}</table>")

    chunks = chunk_elements([table], max_characters=100)

    assert len(chunks) > 1
    expected = [table] if expect_orig_elements else None
    assert all(chunk.metadata.orig_elements == expected for chunk in chunks)


def test_skip_table_chunking_passes_oversized_table_through_unchanged():
    table_text = "cell " * 200  # 1000 chars, well above max_characters=100
    table = Table(table_text.strip())
    text_before = Text("Hello world")
    text_after = Text("Goodbye world")

    chunks = chunk_elements(
        [text_before, table, text_after],
        max_characters=100,
        skip_table_chunking=True,
    )

    assert len(chunks) == 3
    assert isinstance(chunks[0], CompositeElement)
    assert isinstance(chunks[1], Table)
    assert isinstance(chunks[2], CompositeElement)
    # -- table text is unchanged --
    assert chunks[1].text == table_text.strip()


def test_skip_table_chunking_clears_the_parent_id_it_cannot_preserve_without_mutating_the_input():
    title = Title("A heading")
    table = Table("cell text", element_id="table-id")
    table.metadata.parent_id = title.id

    chunks = chunk_elements([title, table], skip_table_chunking=True)

    assert isinstance(chunks[1], Table)
    assert chunks[1].text == "cell text"
    assert chunks[1].id == table.id
    assert chunks[1].metadata.parent_id is None
    # -- the input elements belong to the caller --
    assert table.metadata.parent_id == title.id


def test_skip_table_chunking_passes_a_table_with_no_parent_through_as_the_same_element():
    table = Table("cell text")

    chunks = chunk_elements([Text("Hello world"), table], skip_table_chunking=True)

    assert chunks[1] is table


def test_skip_table_chunking_does_not_affect_text_element_chunking():
    long_text = Text("word " * 200)
    table = Table("small table")

    chunks = chunk_elements(
        [long_text, table],
        max_characters=100,
        skip_table_chunking=True,
    )

    # -- long text element is still split, table is still isolated --
    text_chunks = [c for c in chunks if isinstance(c, CompositeElement)]
    table_chunks = [c for c in chunks if isinstance(c, Table)]
    assert len(text_chunks) > 1
    assert len(table_chunks) == 1
    assert table_chunks[0].text == "small table"


def test_it_does_not_emit_a_chunk_holding_only_the_overlap_when_overlap_all_splits_an_element():
    elements = [
        Text("Lorem ipsum dolor sit amet, consectetur."),
        Text("In rhoncus ipsum sed lectus porta volutpat, ut aliquet magna."),
    ]

    chunks = chunk_elements(elements, max_characters=50, overlap=10, overlap_all=True)

    assert [c.text for c in chunks] == [
        "Lorem ipsum dolor sit amet, consectetur.",
        # -- the overlap prefix shares a chunk with the start of the split element --
        "nsectetur.\n\nIn rhoncus ipsum sed lectus porta",
        "tus porta volutpat, ut aliquet magna.",
    ]


def test_high_overlap_does_not_emit_a_carried_prefix_as_a_chunk():
    chunks = chunk_elements(
        [Text("abcdefghij"), Text("klmnopqrstuvwxyz")],
        max_characters=11,
        overlap=10,
        overlap_all=True,
    )

    assert chunks[0].text == "abcdefghij"
    assert chunks[1].text == "klmnopqrstu"
    assert all(len(chunk.text) <= 11 for chunk in chunks)
    assert chunks[-1].text.endswith("z")


def test_whitespace_in_a_code_snippet_does_not_amplify_chunks():
    chunks = chunk_elements(
        [CodeSnippet("x" * 999 + " " * 1000 + "z")],
        max_characters=1000,
        overlap=999,
    )

    assert len(chunks) == 2
    assert chunks[0].text == "x" * 999
    assert chunks[-1].text.endswith("z")


def test_carried_prefix_followed_by_leading_code_whitespace_has_no_empty_chunk():
    chunks = chunk_elements(
        [Text("abcdefghij"), CodeSnippet(" " * 50 + "z")],
        max_characters=50,
        overlap=10,
        overlap_all=True,
    )

    assert [chunk.text for chunk in chunks] == ["abcdefghij", "z"]
    assert not chunks[1].metadata.is_continuation


# ------------------------------------------------------------------------------------------------
# UNIT TESTS
# ------------------------------------------------------------------------------------------------


class Describe_chunk_elements:
    """Unit-test suite for `unstructured.chunking.basic.chunk_elements()` function."""

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"include_orig_elements": True}, True),
            ({"include_orig_elements": False}, False),
            ({"include_orig_elements": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_include_orig_elements_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_elements_: Mock
    ):
        # -- this line would raise if "include_orig_elements" was not an available parameter on
        # -- `chunk_elements()`.
        chunk_elements([], **kwargs)

        _, opts = _chunk_elements_.call_args.args
        assert opts.include_orig_elements is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"repeat_table_headers": True}, True),
            ({"repeat_table_headers": False}, False),
            ({"repeat_table_headers": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_repeat_table_headers_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_elements_: Mock
    ):
        # -- this line would raise if "repeat_table_headers" was not an available parameter on
        # -- `chunk_elements()`.
        chunk_elements([], **kwargs)

        _, opts = _chunk_elements_.call_args.args
        assert opts.repeat_table_headers is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"skip_table_chunking": True}, True),
            ({"skip_table_chunking": False}, False),
            ({"skip_table_chunking": None}, False),
            ({}, False),
        ],
    )
    def it_supports_the_skip_table_chunking_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_elements_: Mock
    ):
        chunk_elements([], **kwargs)

        _, opts = _chunk_elements_.call_args.args
        assert opts.skip_table_chunking is expected_value

    @pytest.mark.parametrize(
        ("kwargs", "expected_value"),
        [
            ({"isolate_table": True}, True),
            ({"isolate_table": False}, False),
            ({"isolate_table": None}, True),
            ({}, True),
        ],
    )
    def it_supports_the_isolate_table_option(
        self, kwargs: dict[str, Any], expected_value: bool, _chunk_elements_: Mock
    ):
        chunk_elements([], **kwargs)

        _, opts = _chunk_elements_.call_args.args
        assert opts.isolate_table is expected_value

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def _chunk_elements_(self, request: FixtureRequest):
        return function_mock(request, "unstructured.chunking.basic._chunk_elements")
