"""Regression coverage for semantic cells, producer text, and saved table chunks."""

from __future__ import annotations

import copy

import pytest
from lxml.html import fragment_fromstring

from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.dispatch import reconstruct_table_from_chunks
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import ElementMetadata, Table
from unstructured.partition.html.transformations import (
    ontology_to_unstructured_elements,
    parse_html_to_ontology,
)
from unstructured.staging.base import elements_from_dicts


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("cell_tag", ["td", "th"])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
def test_semantic_form_cell_attributes_survive_conversion_and_chunking(
    chunker, cell_tag, max_characters
):
    html = (
        '<body class="Document"><table>'
        + "".join(
            f'<tr><{cell_tag} class="FormFieldValue" value="entered{i}" colspan="2" '
            f'onclick="alert(1)"></{cell_tag}><td>row{i} value{i}</td></tr>'
            for i in range(6)
        )
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    expected = [word for i in range(6) for word in (f"entered{i}", f"row{i}", f"value{i}")]
    assert table.text.split() == expected
    original = copy.deepcopy(table.to_dict())
    source = fragment_fromstring(table.metadata.text_as_html)
    cells = source.xpath(f"./tr/{cell_tag}[1]")
    assert [cell.get("colspan") for cell in cells] == ["2"] * 6
    assert source.xpath(f"./tr/{cell_tag}/input/@value") == [f"entered{i}" for i in range(6)]
    assert not source.xpath(".//*[@onclick]")

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert [
        value
        for chunk in chunks
        for value in fragment_fromstring(chunk.metadata.text_as_html).xpath(".//input/@value")
    ] == [f"entered{i}" for i in range(6)]
    assert table.to_dict() == original
    assert all(chunk.metadata.orig_elements[0].to_dict() == original for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("cell_tag", ["td", "th"])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("add_img_alt_text", [False, True])
def test_semantic_image_cell_attributes_and_text_policy_survive_chunking(
    chunker, cell_tag, max_characters, add_img_alt_text
):
    html = (
        '<body class="Document"><table>'
        + "".join(
            f'<tr><{cell_tag} class="Image" alt="image{i}" src="https://example.com/{i}.png" '
            f'rowspan="1" onerror="alert(1)"></{cell_tag}><td>row{i} value{i}</td></tr>'
            for i in range(6)
        )
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(
        parse_html_to_ontology(html), add_img_alt_text=add_img_alt_text
    )
    expected = [
        word
        for i in range(6)
        for word in (
            [f"image{i}", f"row{i}", f"value{i}"] if add_img_alt_text else [f"row{i}", f"value{i}"]
        )
    ]
    assert table.text.split() == expected
    original = copy.deepcopy(table.to_dict())
    source = fragment_fromstring(table.metadata.text_as_html)
    assert source.xpath(f"./tr/{cell_tag}/img/@src") == [
        f"https://example.com/{i}.png" for i in range(6)
    ]
    assert source.xpath(f"./tr/{cell_tag}/img/@alt") == [f"image{i}" for i in range(6)]
    assert not source.xpath(".//*[@onerror]")

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert [
        value
        for chunk in chunks
        for value in fragment_fromstring(chunk.metadata.text_as_html).xpath(".//img/@alt")
    ] == [f"image{i}" for i in range(6)]
    assert table.to_dict() == original
    assert all(chunk.metadata.orig_elements[0].to_dict() == original for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("ignored_row_child", [False, True])
def test_nested_inline_converter_text_survives_filtering_and_chunking(
    chunker, max_characters, ignored_row_child
):
    ignored = "<template>ignored</template>" if ignored_row_child else ""
    html = (
        '<body class="Document"><table>'
        + "".join(
            f"<tr><td>row{i}</td><td><span><b>123{i}</b></span></td>{ignored}</tr>"
            for i in range(8)
        )
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    assert "&lt;b&gt;" in table.metadata.text_as_html
    assert "<b>" not in table.text
    assert ("ignored" in table.text) is ignored_row_child
    original = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert " ".join(chunk.text for chunk in chunks).split() == [
        word for i in range(8) for word in (f"row{i}", f"123{i}")
    ]
    assert all("<b>" not in chunk.text and "ignored" not in chunk.text for chunk in chunks)
    assert table.to_dict() == original
    assert all(chunk.metadata.orig_elements[0].to_dict() == original for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
def test_literal_markup_selected_by_the_producer_is_not_stripped(chunker, max_characters):
    html = (
        "<table>"
        + "".join(
            f"<tr><td>row{i}</td><td>&lt;b&gt;123{i}&lt;/b&gt;</td><span>ignored</span></tr>"
            for i in range(6)
        )
        + "</table>"
    )
    text = " ".join(f"row{i} <b>123{i}</b> ignored" for i in range(6))
    table = Table(text=text, metadata=ElementMetadata(text_as_html=html))
    original = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert " ".join(chunk.text for chunk in chunks).split() == [
        word for i in range(6) for word in (f"row{i}", f"<b>123{i}</b>")
    ]
    assert table.to_dict() == original


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
def test_unknown_embedded_markup_interpretation_retains_source_text(chunker, max_characters):
    text = "The producer selected a separate description for this table. " * 3
    html = "<table><tr><td>&lt;b&gt;different&lt;/b&gt;</td><span>ignored</span></tr></table>"
    table = Table(text=text, metadata=ElementMetadata(text_as_html=html))
    original = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks).split() == text.split()
    assert (len(chunks) > 1) is (max_characters == 60)
    if max_characters == 60:
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)
    assert table.to_dict() == original


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
def test_nested_inline_header_text_survives_reconstruction(chunker):
    html = (
        '<body class="Document"><table><thead><tr>'
        "<th><span><b>Header</b></span></th><th>Value</th>"
        "<template>ignored</template></tr></thead>"
        + "".join(f"<tr><td>row{i}</td><td>value{i}</td></tr>" for i in range(8))
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    original = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=60, repeat_table_headers=True)

    assert len(chunks) > 1
    assert all(chunk.text.startswith("Header Value ") for chunk in chunks)
    assert all("<b>" not in chunk.text and "ignored" not in chunk.text for chunk in chunks)
    (reconstructed,) = reconstruct_table_from_chunks(chunks)
    assert reconstructed.text.split() == [
        "Header",
        "Value",
        *[word for i in range(8) for word in (f"row{i}", f"value{i}")],
    ]
    assert len(fragment_fromstring(reconstructed.metadata.text_as_html).xpath("./thead/tr")) == 1
    assert table.to_dict() == original


# These values describe already-saved output, not chunks regenerated by today's chunker.
@pytest.mark.parametrize(
    ("header_text", "first_header", "carried_header"),
    [
        (
            "Field",
            "<td>Field<input/></td>",
            '<th scope="col">Field<input value="default"/></th>',
        ),
        (
            "NorthAmerica",
            "<td>NorthAmerica</td>",
            '<th scope="col"><p>North</p><p>America</p></th>',
        ),
        (
            "Field Name",
            "<td>Field<br/>Name</td>",
            '<th scope="col">Field<br/>Name<input value="default"/></th>',
        ),
    ],
    ids=["legacy-input-value", "legacy-block-boundaries", "legacy-line-break"],
)
def test_reconstruction_accepts_fixed_legacy_header_fixtures(
    header_text, first_header, carried_header
):
    saved_chunks = [
        {
            "type": "TableChunk",
            "element_id": f"legacy-{index}",
            "text": f"{header_text} row{index}",
            "metadata": {
                "table_id": "legacy-table",
                "chunk_index": index,
                "num_carried_over_header_rows": int(index > 0),
                "text_as_html": (
                    f"<table><tr>{first_header}</tr><tr><td>row0</td></tr></table>"
                    if index == 0
                    else f"<table><thead><tr>{carried_header}</tr></thead>"
                    f"<tr><td>row{index}</td></tr></table>"
                ),
            },
        }
        for index in range(3)
    ]
    original = copy.deepcopy(saved_chunks)
    chunks = elements_from_dicts(saved_chunks)

    (table,) = reconstruct_table_from_chunks(chunks)

    assert table.text == f"{header_text} row0 row1 row2"
    html = fragment_fromstring(table.metadata.text_as_html)
    assert len(html.xpath("./thead/tr")) == 1
    assert html.xpath("./thead/tr/th/@scope") == ["col"]
    assert html.xpath("./tr/td/text()") == ["row0", "row1", "row2"]
    assert saved_chunks == original
    assert [chunk.text for chunk in chunks] == [f"{header_text} row{index}" for index in range(3)]


@pytest.mark.parametrize(
    ("first_text", "first_header", "carried_text", "carried_header"),
    [
        (
            "Field one",
            '<td>Field<input value="one"/></td>',
            "Field two",
            '<th>Field<input value="two"/></th>',
        ),
        ("A BC", "<td>A</td><td>BC</td>", "AB C", "<th>AB</th><th>C</th>"),
    ],
    ids=["distinct-current-input-values", "distinct-cell-boundaries"],
)
def test_reconstruction_does_not_infer_legacy_headers_from_partial_matches(
    first_text, first_header, carried_text, carried_header
):
    saved_chunks = [
        {
            "type": "TableChunk",
            "text": f"{first_text} row0",
            "metadata": {
                "table_id": "different-headers",
                "chunk_index": 0,
                "num_carried_over_header_rows": 0,
                "text_as_html": (f"<table><tr>{first_header}</tr><tr><td>row0</td></tr></table>"),
            },
        },
        {
            "type": "TableChunk",
            "text": f"{carried_text} row1",
            "metadata": {
                "table_id": "different-headers",
                "chunk_index": 1,
                "num_carried_over_header_rows": 1,
                "text_as_html": (
                    f"<table><thead><tr>{carried_header}</tr></thead><tr><td>row1</td></tr></table>"
                ),
            },
        },
    ]

    (table,) = reconstruct_table_from_chunks(elements_from_dicts(saved_chunks))

    html = fragment_fromstring(table.metadata.text_as_html)
    assert not html.xpath("./thead")
    assert ["".join(cell.itertext()) for cell in html.xpath("./tr[1]/td")] == [
        "".join(cell.itertext()) for cell in fragment_fromstring(f"<tr>{first_header}</tr>")
    ]
    assert html.xpath("./tr[1]/td/input/@value") == fragment_fromstring(
        f"<tr>{first_header}</tr>"
    ).xpath("./td/input/@value")


def test_reconstruction_keeps_unknown_text_instead_of_stripping_a_near_prefix():
    chunks = elements_from_dicts(
        [
            {
                "type": "TableChunk",
                "text": "Field row0",
                "metadata": {
                    "table_id": "unknown-text",
                    "chunk_index": 0,
                    "num_carried_over_header_rows": 0,
                    "text_as_html": (
                        "<table><tr><td>Field</td></tr><tr><td>row0</td></tr></table>"
                    ),
                },
            },
            {
                "type": "TableChunk",
                "text": "Fieldish row1",
                "metadata": {
                    "table_id": "unknown-text",
                    "chunk_index": 1,
                    "num_carried_over_header_rows": 1,
                    "text_as_html": (
                        "<table><thead><tr><th>Field</th></tr></thead>"
                        "<tr><td>row1</td></tr></table>"
                    ),
                },
            },
        ]
    )

    (table,) = reconstruct_table_from_chunks(chunks)

    assert table.text == "Field row0 Fieldish row1"


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("nested_body", [False, True], ids=["plain-body", "nested-inline-body"])
@pytest.mark.parametrize(
    ("semantic_class", "add_img_alt_text"),
    [("FormFieldValue", True), ("Image", False), ("Image", True)],
    ids=["form-value", "image-without-alt", "image-with-alt"],
)
def test_semantic_void_cell_bodies_precede_the_attribute_values(
    chunker, max_characters, nested_body, semantic_class, add_img_alt_text
):
    rows = []
    for i in range(6):
        body = f"<span><b>label{i}</b></span>" if nested_body else f"label{i}"
        attribute = (
            f'value="entered{i}"' if semantic_class == "FormFieldValue" else f'alt="image{i}"'
        )
        rows.append(
            f'<tr><td class="{semantic_class}" {attribute}>{body}</td><td>row{i} value{i}</td></tr>'
        )
    html = '<body class="Document"><table>' + "".join(rows) + "</table></body>"
    (table,) = ontology_to_unstructured_elements(
        parse_html_to_ontology(html), add_img_alt_text=add_img_alt_text
    )
    expected = [
        word
        for i in range(6)
        for word in (
            [f"label{i}", f"entered{i}", f"row{i}", f"value{i}"]
            if semantic_class == "FormFieldValue"
            else (
                [f"label{i}", f"image{i}", f"row{i}", f"value{i}"]
                if add_img_alt_text
                else [f"label{i}", f"row{i}", f"value{i}"]
            )
        )
    ]
    assert table.text.split() == expected
    original = copy.deepcopy(table.to_dict())
    source = fragment_fromstring(table.metadata.text_as_html)
    semantic_values = source.xpath("./tr/td/input | ./tr/td/img")
    assert len(semantic_values) == 6
    assert all(len(value) == 0 and not value.text for value in semantic_values)
    assert len(source.xpath("./tr/td/span")) == 6

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert all(chunk.metadata.text_as_html is not None for chunk in chunks)
    assert table.to_dict() == original
    assert all(chunk.metadata.orig_elements[0].to_dict() == original for chunk in chunks)


def test_literal_less_than_with_different_spacing_still_splits_by_row():
    rows = "<tr><td>&lt;5 ppm</td></tr>" * 16
    html = f"<table><tr><th>Limit</th></tr>{rows}</table>"
    table = Table("Limit" + " < 5 ppm" * 16, metadata=ElementMetadata(text_as_html=html))
    chunks = chunk_elements([table], max_characters=100)
    assert len(chunks) > 1
    assert all(chunk.metadata.text_as_html for chunk in chunks)


def test_legacy_chunk_with_non_cell_data_preserves_one_header():
    from unstructured.documents.elements import TableChunk

    def chunk(index, count):
        html = (
            "<table><tr><th>Item</th><th>Amount</th></tr>"
            f"<tr><td>Widget{index}</td><span>${index}</span></tr></table>"
        )
        return TableChunk(
            f"Item Amount Widget{index} ${index}",
            metadata=ElementMetadata(
                text_as_html=html,
                table_id="saved",
                chunk_index=index,
                num_carried_over_header_rows=count,
            ),
        )

    (table,) = reconstruct_table_from_chunks([chunk(1, 0), chunk(2, 1)])
    assert table.text.count("Item Amount") == 1
    assert "<thead>" in table.metadata.text_as_html


@pytest.mark.parametrize("limit", [60, 5000])
def test_literal_measurement_values_stay_in_table_html(limit):
    rows = "<tr><td>&lt;LOQ</td><td>x&lt;y</td><td>List&lt;String&gt;</td></tr>" * 12
    html = f'<body class="Document"><table>{rows}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=limit)
    assert (len(chunks) > 1) is (limit == 60)
    for chunk in chunks:
        assert "&lt;LOQ" in chunk.metadata.text_as_html
        assert "x&lt;y" in chunk.metadata.text_as_html
        assert "List&lt;String" in chunk.metadata.text_as_html


def test_adjacent_links_do_not_hide_the_image_text_policy():
    rows = '<tr><td><a>Link1</a><a>Link2</a></td><td><img alt="logo"/></td></tr>' * 12
    html = f"<table>{rows}</table>"
    table = Table("Link1 Link2 logo " * 12, metadata=ElementMetadata(text_as_html=html))
    chunks = chunk_elements([table], max_characters=60)
    assert len(chunks) > 1
    assert all(chunk.metadata.text_as_html for chunk in chunks)
    assert all("logo" in chunk.text for chunk in chunks)


@pytest.mark.parametrize("limit", [90, 5000])
@pytest.mark.parametrize(
    "cell",
    [
        '<td><img alt="logo"/></td><td>&lt;LOQ x&lt;y</td>',
        "<td><span><b>Lead</b></span></td><td>&lt;LOQ x&lt;y</td>",
        "<td><span><b>Pb</b> &lt;LOQ x&lt;y</span></td>",
    ],
)
def test_v2_measurements_survive_mixed_markup_and_image_policies(limit, cell):
    rows = f"<tr>{cell}</tr>" * 12
    html = f'<body class="Document"><table>{rows}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=limit)
    assert (len(chunks) > 1) is (limit == 90)
    for chunk in chunks:
        assert "<LOQ" in chunk.text
        assert "x<y" in chunk.text
        assert chunk.metadata.text_as_html
        rendered = fragment_fromstring(chunk.metadata.text_as_html).text_content()
        assert "<LOQ" in rendered
        assert "x<y" in rendered
    assert sum(chunk.text.count("<LOQ") for chunk in chunks) == 12


def test_v2_recovers_header_cells_from_ontology_class():
    header = '<tr><td class="TableCellHeader">Analyte</td></tr>'
    rows = "<tr><td>Lead measurement</td></tr>" * 12
    html = f'<body class="Document"><table>{header}{rows}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=65, repeat_table_headers=True)
    assert len(chunks) > 1
    assert all(chunk.text.startswith("Analyte ") for chunk in chunks)
    assert all(chunk.metadata.num_carried_over_header_rows == 1 for chunk in chunks[1:])


@pytest.mark.parametrize("limit", [60, 5000])
@pytest.mark.parametrize("literal", ["<LOQ", "x<y"])
def test_v2_collapsed_cell_preserves_a_trailing_literal_and_repeats_its_header(limit, literal):
    row = f"<tr><td><span><b>Pb</b> {literal.replace('<', '&lt;')}</span></td></tr>"
    header = "<tr><th>Result</th></tr>"
    html = f'<body class="Document"><table>{header}{row * 16}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=limit, repeat_table_headers=True)
    assert (len(chunks) > 1) is (limit == 60)
    assert sum(chunk.text.count(literal) for chunk in chunks) == 16
    for chunk in chunks:
        assert chunk.text.startswith("Result ")
        assert chunk.metadata.text_as_html
        rendered = fragment_fromstring(chunk.metadata.text_as_html).text_content()
        assert literal in rendered
        assert "Pb" in rendered


@pytest.mark.parametrize("limit", [60, 5000])
def test_collapsed_mathml_with_image_keeps_table_html_and_headers(limit):
    row = '<tr><td><span><math><mi>x</mi></math></span></td><td><img alt="logo"/></td></tr>'
    header = "<tr><th>Result</th><th>Image</th></tr>"
    html = f'<body class="Document"><table>{header}{row * 16}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=limit, repeat_table_headers=True)
    assert (len(chunks) > 1) is (limit == 60)
    for chunk in chunks:
        assert chunk.metadata.text_as_html
        rendered = fragment_fromstring(chunk.metadata.text_as_html)
        assert rendered.xpath(".//tr")[0][0].text_content().strip() == "Result"
        assert rendered.xpath(".//tr")[1][0].text_content().strip() == "x"
        assert "logo" in chunk.text


@pytest.mark.parametrize("limit", [60, 5000])
@pytest.mark.parametrize(("literal", "saved"), [("<LOQ", "Pb"), ("x<y", "Pb x")])
def test_saved_collapsed_cell_keeps_literals_missing_from_producer_text(limit, literal, saved):
    value = literal.replace("<", "&lt;")
    row = f"<tr><td><span>&lt;b&gt;Pb&lt;/b&gt; {value}</span></td></tr>"
    html = f"<table><tr><th>Result</th></tr>{row * 20}</table>"
    table = Table("Result" + f" {saved}" * 20, metadata=ElementMetadata(text_as_html=html))
    chunks = chunk_elements([table], max_characters=limit, repeat_table_headers=True)
    assert (len(chunks) > 1) is (limit == 60)
    cells = [
        row[0].text_content().strip()
        for chunk in chunks
        for row in fragment_fromstring(chunk.metadata.text_as_html).xpath(".//tr")[1:]
    ]
    assert cells == [f"Pb {literal}"] * 20


def test_repeated_header_uses_same_collapsed_text_as_first_chunk():
    header = "<tr><th><span><b>Result</b></span></th></tr>"
    rows = "<tr><td>Lead measurement</td></tr>" * 12
    html = f'<body class="Document"><table>{header}{rows}</table></body>'
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    chunks = chunk_elements([table], max_characters=65, repeat_table_headers=True)
    assert len(chunks) > 1
    for chunk in chunks:
        rendered = fragment_fromstring(chunk.metadata.text_as_html)
        assert rendered.xpath(".//tr")[0].text_content().strip() == "Result"


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("limit", [90, 5000])
def test_saved_bidi_cell_and_logo_keep_headers_and_literal_types(chunker, limit):
    header = "<tr><th>Result</th><th>Image</th><th>Value</th></tr>"
    row = (
        "<tr><td>&lt;b&gt;&lt;bdi&gt;x&lt;/bdi&gt;&lt;/b&gt;</td>"
        '<td><img alt="logo"/></td><td>&lt;LOQ List&lt;String&gt;</td></tr>'
    )
    html = f"<table>{header}{row * 12}</table>"
    text = "Result Image Value" + " x logo <LOQ List<String>" * 12
    table = Table(text, metadata=ElementMetadata(text_as_html=html))

    chunks = chunker([table], max_characters=limit, repeat_table_headers=True)

    assert (len(chunks) > 1) is (limit == 90)
    assert sum(chunk.text.count("logo") for chunk in chunks) == 12
    for chunk in chunks:
        assert chunk.text.startswith("Result Image Value ")
        assert chunk.metadata.text_as_html
        rendered = fragment_fromstring(chunk.metadata.text_as_html)
        assert rendered.xpath(".//tr")[0][0].text_content().strip() == "Result"
        for row_element in rendered.xpath(".//tr")[1:]:
            assert row_element[0].text_content().strip() == "x"
            assert row_element[2].text_content().strip() == "<LOQ List<String>"


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("limit", [60, 5000])
@pytest.mark.parametrize("tag", ["template", "style"])
def test_image_policy_ignores_inert_row_and_cell_content(chunker, limit, tag):
    row = f'<tr><td><img alt="Yes"/><{tag}>hidden</{tag}> visible</td><script>hidden</script></tr>'
    html = f"<table><tr><th>Flag</th></tr>{row * 12}</table>"
    table = Table("Flag" + " Yes visible" * 12, metadata=ElementMetadata(text_as_html=html))

    chunks = chunker([table], max_characters=limit, repeat_table_headers=True)

    assert (len(chunks) > 1) is (limit == 60)
    assert sum(chunk.text.count("Yes") for chunk in chunks) == 12
    assert sum(chunk.text.count("visible") for chunk in chunks) == 12
    for chunk in chunks:
        assert chunk.text.startswith("Flag ")
        assert "hidden" not in chunk.text
        assert chunk.metadata.text_as_html
        assert "hidden" not in chunk.metadata.text_as_html
        rendered = fragment_fromstring(chunk.metadata.text_as_html)
        assert rendered.xpath(".//tr")[0][0].text_content().strip() == "Flag"
