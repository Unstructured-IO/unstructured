"""Exercise HTML row traversal through public table chunking."""

from __future__ import annotations

import copy

import pytest
from lxml.html import fragment_fromstring

from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.dispatch import reconstruct_table_from_chunks
from unstructured.chunking.title import chunk_by_title
from unstructured.common.html_table import HtmlTable
from unstructured.documents.elements import ElementMetadata, Table
from unstructured.file_utils.model import FileType
from unstructured.partition.html.transformations import (
    ontology_to_unstructured_elements,
    parse_html_to_ontology,
)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("ignored_row_child", [False, True])
@pytest.mark.parametrize(
    ("input_attributes", "include_option_value"),
    [
        ('type="checkbox"', False),
        ('type="RADIO"', False),
        ('class="Checkbox"', False),
        ('class="RadioButton" type="text"', False),
        ('class="FormFieldValue" type="checkbox"', True),
    ],
    ids=["checkbox", "radio", "checkbox-class", "radio-class", "generic-class"],
)
def test_converter_input_text_policy_survives_table_chunking(
    chunker, max_characters, ignored_row_child, input_attributes, include_option_value
):
    ignored = "<template>ignored</template>" if ignored_row_child else ""
    rows = []
    for i in range(6):
        checked = " checked" if i % 2 else ""
        rows.append(
            f'<tr><td>row{i} <input {input_attributes} value="option{i}"{checked}></td>'
            f'<td><input value="entered{i}"> value{i}</td>{ignored}</tr>'
        )
    html = '<body class="Document"><table>' + "".join(rows) + "</table></body>"
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    source = copy.deepcopy(table.to_dict())
    expected = [
        word
        for i in range(6)
        for word in (
            [f"row{i}", f"option{i}", f"entered{i}", f"value{i}"]
            if include_option_value
            else [f"row{i}", f"entered{i}", f"value{i}"]
        )
    ]
    assert ("option0" in table.text) is include_option_value
    assert ("ignored" in table.text) is ignored_row_child

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert (len(chunks) > 1) is (max_characters == 60)
    assert all(chunk.metadata.text_as_html is not None for chunk in chunks)
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    emitted_inputs = [
        element
        for chunk in chunks
        for element in fragment_fromstring(chunk.metadata.text_as_html).xpath(".//input")
    ]
    source_inputs = fragment_fromstring(source["metadata"]["text_as_html"]).xpath(".//input")
    assert [
        (
            element.get("type"),
            element.get("class"),
            element.get("value"),
            "checked" in element.attrib,
        )
        for element in emitted_inputs
    ] == [
        (
            element.get("type"),
            element.get("class"),
            element.get("value"),
            "checked" in element.attrib,
        )
        for element in source_inputs
    ]


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("input_type", ["checkbox", "radio"])
def test_converter_input_text_policy_survives_repeated_header_reconstruction(chunker, input_type):
    html = (
        '<body class="Document"><table><thead><tr>'
        f'<th><input type="{input_type}" value="option" checked> Header</th>'
        '<th><input value="entered"></th></tr></thead>'
        + "".join(f"<tr><td>row{i}</td><td>value{i}</td></tr>" for i in range(6))
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(parse_html_to_ontology(html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=60, repeat_table_headers=True)

    assert len(chunks) > 1
    assert all(chunk.text.startswith("Header entered ") for chunk in chunks)
    assert all("option" not in chunk.text for chunk in chunks)
    assert all(chunk.metadata.num_carried_over_header_rows == 1 for chunk in chunks[1:])
    (reconstructed,) = reconstruct_table_from_chunks(chunks)
    assert reconstructed.text.split() == table.text.split()
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("add_img_alt_text", [False, True])
@pytest.mark.parametrize("ignored_row_child", [False, True])
def test_converter_image_text_policy_survives_table_chunking(
    chunker, max_characters, add_img_alt_text, ignored_row_child
):
    ignored = "<template>ignored</template>" if ignored_row_child else ""
    html = (
        '<body class="Document"><table>'
        + "".join(
            f'<tr><td>row{i}</td><td><img alt="image{i}"> value{i}</td>{ignored}</tr>'
            for i in range(6)
        )
        + "</table></body>"
    )
    elements = ontology_to_unstructured_elements(
        parse_html_to_ontology(html), add_img_alt_text=add_img_alt_text
    )
    (table,) = (element for element in elements if isinstance(element, Table))
    source = copy.deepcopy(table.to_dict())
    source_html = table.metadata.text_as_html
    assert fragment_fromstring(source_html).xpath(".//img/@alt") == [
        f"image{i}" for i in range(6)
    ], "excluding descriptions from text deliberately keeps their HTML attributes"
    expected = [
        word
        for i in range(6)
        for word in (
            [f"row{i}", f"image{i}", f"value{i}"] if add_img_alt_text else [f"row{i}", f"value{i}"]
        )
    ]
    assert ("image0" in table.text) is add_img_alt_text
    assert ("ignored" in table.text) is ignored_row_child

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert (len(chunks) > 1) is (max_characters == 60)
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 5000:
        assert fragment_fromstring(chunks[0].metadata.text_as_html).xpath(".//img/@alt") == [
            f"image{i}" for i in range(6)
        ]
    else:
        assert all(chunk.metadata.text_as_html is not None for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
@pytest.mark.parametrize("add_img_alt_text", [False, True])
def test_converter_image_policy_survives_repeated_header_reconstruction(
    chunker, max_characters, add_img_alt_text
):
    html = (
        '<body class="Document"><table><thead><tr>'
        '<th><img alt="label"> Header</th><th>Value</th></tr></thead>'
        + "".join(f"<tr><td>row{i}</td><td>value{i}</td></tr>" for i in range(6))
        + "</table></body>"
    )
    (table,) = ontology_to_unstructured_elements(
        parse_html_to_ontology(html), add_img_alt_text=add_img_alt_text
    )
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=True)

    assert (len(chunks) > 1) is (max_characters == 60)
    assert all(("label" in chunk.text) is add_img_alt_text for chunk in chunks)
    if max_characters == 60:
        assert all(chunk.metadata.num_carried_over_header_rows == 1 for chunk in chunks[1:])
        assert all(
            fragment_fromstring(chunk.metadata.text_as_html).xpath("./thead/tr/th/img/@alt")
            == ["label"]
            for chunk in chunks[1:]
        )
        (reconstructed,) = reconstruct_table_from_chunks(chunks)
        assert reconstructed.text.split() == table.text.split()
    else:
        assert chunks[0].text.split() == table.text.split()
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [60, 5000], ids=["split", "fits"])
def test_unknown_table_image_text_policy_keeps_the_producers_text(chunker, max_characters):
    text = "The word image0 belongs to a separately selected cell. " * 4
    html = (
        '<table><tr><td>Different source text</td><td><img alt="image0"></td>'
        "<template>ignored</template></tr></table>"
    )
    table = Table(text, metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks).split() == text.split()
    assert (len(chunks) > 1) is (max_characters == 60)
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 60:
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [50, 5000], ids=["split", "fits"])
@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        (
            "Revenue report for the current quarter<caption>Revenue</caption> units"
            "<tr><td>123</td><template>ignored</template></tr> total",
            "Revenue report for the current quarter Revenue units 123 total",
        ),
        (
            "<caption><span/></caption>units<tr><td/><td/><td/><template>ignored</template></tr>",
            "units",
        ),
        *[
            (
                f"<{tag}>not-visible</{tag}>{'units ' * 12}"
                "<tr><td/><template>ignored</template></tr>",
                "units " * 12,
            )
            for tag in ["script", "style", "template"]
        ],
        (
            "before<tbody>group-start<tr>ignored-row-text<td>123</td>ignored-cell-tail"
            "<template>ignored</template>ignored-template-tail</tr>group-end</tbody>after",
            "before group-start 123 group-end after",
        ),
    ],
    ids=[
        "table-text-and-tails",
        "caption-tail-only",
        "script-tail",
        "style-tail",
        "template-tail",
        "row-group-tails",
    ],
)
def test_filtered_table_keeps_visible_table_text_and_tails(
    chunker, max_characters, contents, expected
):
    html = f"<table>{contents}</table>"
    table = Table(f"{expected} ignored", metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert " ".join(chunk.text for chunk in chunks).split() == expected.split()
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 50:
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)
        if len(expected) > max_characters:
            assert len(chunks) > 1
    else:
        assert len(chunks) == 1


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [50, 5000], ids=["split", "fits"])
@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        (
            "Revenue report for the current quarter<caption>Revenue</caption> units"
            "<tr><td>123</td><template>ignored</template></tr> total",
            "Revenue report for the current quarter Revenue units 123 total",
        ),
        (
            "<caption><span/></caption>units<tr><td/><td/><td/><template>ignored</template></tr>",
            "units",
        ),
        (
            "before<tbody>group-start<tr>ignored-row-text<td>123</td>ignored-cell-tail"
            "<template>ignored</template>ignored-template-tail</tr>group-end</tbody>after",
            "before group-start 123 group-end after",
        ),
    ],
    ids=["table-text-and-tails", "caption-tail-only", "row-group-tails"],
)
def test_converter_table_level_text_survives_filtering_and_chunking(
    chunker, max_characters, contents, expected
):
    (table,) = ontology_to_unstructured_elements(
        parse_html_to_ontology(f'<body class="Document"><table>{contents}</table></body>')
    )
    source = copy.deepcopy(table.to_dict())
    assert "ignored" in table.text

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert " ".join(chunk.text for chunk in chunks).split() == expected.split()
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 50:
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)
        if len(expected) > max_characters:
            assert len(chunks) > 1
    else:
        assert len(chunks) == 1


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [50, 80])
@pytest.mark.parametrize(
    "non_cell",
    [
        "<!-- layout marker -->",
        "<?layout marker?>",
        "<template>hidden</template>",
        "<script>hidden</script>",
    ],
)
def test_table_chunks_skip_non_cell_children(chunker, max_characters: int, non_cell: str):
    html = (
        "<table>"
        + "".join(
            f"<tr>{non_cell}<td>row{i}</td>{non_cell}<td>value{i}</td>{non_cell}</tr>"
            for i in range(3)
        )
        + "</table>"
    )
    expected = [text for i in range(3) for text in (f"row{i}", f"value{i}")]
    table = Table(" ".join(expected), metadata=ElementMetadata(text_as_html=html))

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks).split() == expected
    assert all(chunk.metadata.text_as_html for chunk in chunks)
    assert [
        "".join(cell.itertext())
        for chunk in chunks
        for cell in fragment_fromstring(chunk.metadata.text_as_html).xpath("./tr/td | ./tr/th")
    ] == expected
    assert table.metadata.text_as_html == html
    assert table.text.split() == expected


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize(
    "non_cell",
    [
        "<template>{payload}</template>",
        "<script>{payload}</script>",
        "<!-- {payload} -->",
        "<?layout {payload}?>",
    ],
)
def test_ignored_row_payload_does_not_leak_into_chunk_html(chunker, non_cell: str):
    payload = "HIDDEN" * 2_000
    html = f"<table><tr><td>A</td>{non_cell.format(payload=payload)}</tr></table>"
    table = Table("A", metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=500)

    assert [chunk.text for chunk in chunks] == ["A"]
    assert chunks[0].metadata.text_as_html == "<table><tr><td>A</td></tr></table>"
    assert table.to_dict() == source
    assert chunks[0].metadata.orig_elements[0].to_dict() == source


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("route", ["fits", "fits_after_filtering", "splits"])
def test_filtered_table_text_matches_html_for_every_chunking_route(chunker, route):
    hidden = "hidden"
    padding = ' data-padding="' + "x" * 1000 + '"' if route == "fits_after_filtering" else ""
    values = [f"value{i}xxxxxxxxxx" for i in range(8 if route == "splits" else 1)]
    html = (
        "<table>"
        + "".join(
            f"<tr><td>{value}</td><template{padding}>{hidden}</template></tr>" for value in values
        )
        + "</table>"
    )
    table = Table(
        " ".join(f"{value} {hidden}" for value in values),
        metadata=ElementMetadata(text_as_html=html),
    )
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=80, repeat_table_headers=False)

    assert " ".join(chunk.text for chunk in chunks).split() == values
    assert (len(chunks) > 1) is (route == "splits")
    assert all("hidden" not in chunk.metadata.text_as_html for chunk in chunks)
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("filetype", [FileType.PPT.mime_type, FileType.PPTX.mime_type])
@pytest.mark.parametrize("max_characters", [80, 500])
def test_filtering_keeps_powerpoint_text_that_was_already_absent_from_html(
    chunker, filetype, max_characters
):
    text = "Visible " + "covered " * 30
    table = Table(
        text,
        metadata=ElementMetadata(
            text_as_html="<table><tr><td>Visible</td><template>ignored</template></tr></table>",
            filetype=filetype,
        ),
    )

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks).split() == text.split()
    if max_characters == 80:
        assert len(chunks) > 1
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [12, 500], ids=["text-only", "fits"])
def test_filtered_table_text_keeps_complete_inline_cell_values(chunker, max_characters):
    html = (
        "<table><tr><td>12<b>34</b></td><td><b>ID</b><i>001</i></td>"
        "<template>hidden</template></tr><tr><td>next<br/>line</td><td/>"
        "<td>two <b>words</b></td></tr></table>"
    )
    table = Table(
        "1234 ID001 hidden next line two words",
        metadata=ElementMetadata(text_as_html=html),
    )
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks) == "1234 ID001 next line two words"
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 12:
        assert len(chunks) > 1
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)
    else:
        assert len(chunks) == 1
        assert "hidden" not in chunks[0].metadata.text_as_html


def test_working_rows_keep_cell_markup_and_original_non_cell_source():
    html = (
        '<table><thead><tr data-row="original"><!-- layout -->'
        "<template>hidden</template><th><b>Header</b></th>"
        '<th colspan="2">Value</th></tr></thead></table>'
    )

    table = HtmlTable.from_html_text(html)
    (row,) = table.iter_rows()

    assert row.is_header
    assert row.html == '<tr><td><b>Header</b></td><td colspan="2">Value</td></tr>'
    assert list(row.iter_cell_texts()) == ["Header", "Value"]
    original = fragment_fromstring(row.source_html)
    assert original.get("data-row") == "original"
    assert not original.xpath("./template | ./comment()")
    assert original.xpath("./th/@colspan") == ["2"]


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [12, 500], ids=["text-only", "fits"])
@pytest.mark.parametrize(
    ("caption", "cell", "ignored", "source_text", "expected"),
    [
        (
            "Results summary",
            "12<b>34</b>",
            "<template>hidden</template>",
            "Results summary 1234 hidden",
            "Results summary 1234",
        ),
        (
            "Results summary",
            "",
            "<template>hidden</template>",
            "Results summary hidden",
            "Results summary",
        ),
        ("", "<p>12</p><p>34</p>", "<template>hidden</template>", "12 34 hidden", "12 34"),
        ("", '<input value="123">', "<template>hidden</template>", "123 hidden", "123"),
        ("", '<img alt="Yes">', "<template>hidden</template>", "Yes hidden", "Yes"),
        ("", "Kept cell", '<input value="hidden">', "Kept cell hidden", "Kept cell"),
        ("", "Kept cell", '<img alt="hidden">', "Kept cell hidden", "Kept cell"),
    ],
    ids=[
        "caption",
        "caption-empty-cell",
        "paragraphs",
        "cell-input",
        "cell-image",
        "row-input",
        "row-image",
    ],
)
def test_filtered_text_retains_semantic_content(
    chunker, max_characters, caption, cell, ignored, source_text, expected
):
    caption_html = f"<caption>{caption}</caption>" if caption else ""
    html = f"<table>{caption_html}<tr><td>{cell}</td>{ignored}</tr></table>"
    table = Table(source_text, metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks) == expected
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 12:
        assert all(chunk.metadata.text_as_html is None for chunk in chunks)
    else:
        assert len(chunks) == 1
        assert "hidden" not in chunks[0].metadata.text_as_html
        if caption:
            assert fragment_fromstring(chunks[0].metadata.text_as_html).xpath(
                "./caption/text()"
            ) == [caption]
        if "input" in cell:
            assert fragment_fromstring(chunks[0].metadata.text_as_html).xpath(
                ".//input/@value"
            ) == ["123"]
        if "img" in cell:
            assert fragment_fromstring(chunks[0].metadata.text_as_html).xpath(".//img/@alt") == [
                "Yes"
            ]


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [12, 500], ids=["text-only", "fits"])
@pytest.mark.parametrize("tag", ["script", "style", "template"])
@pytest.mark.parametrize("location", ["table", "caption"])
def test_filtered_caption_does_not_adopt_hidden_table_content(
    chunker, max_characters, tag, location
):
    hidden = f"<{tag}>not-visible</{tag}>"
    caption = (
        f"<caption>Revenue{hidden} units</caption>"
        if location == "caption"
        else f"<caption>Revenue units</caption>{hidden}"
    )
    html = f"<table>{caption}<tr><td>123</td><template>hidden</template></tr></table>"
    table = Table("Revenue units 123 hidden", metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters)

    assert " ".join(chunk.text for chunk in chunks) == "Revenue units 123"
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    if max_characters == 500:
        assert "not-visible" not in chunks[0].metadata.text_as_html


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
def test_filtered_caption_survives_a_window_that_would_otherwise_split_html_rows(chunker):
    caption = "Revenue (USD thousands)"
    values = [f"revenue-{index}" for index in range(12)]
    html = (
        f"<table><caption>{caption}</caption>"
        + "".join(f"<tr><td>{value}</td><template>hidden</template></tr>" for value in values)
        + "</table>"
    )
    table = Table(
        f"{caption} " + " ".join(values) + " hidden", metadata=ElementMetadata(text_as_html=html)
    )
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=64)

    assert len(chunks) > 1
    assert " ".join(chunk.text for chunk in chunks) == f"{caption} " + " ".join(values)
    assert all(len(chunk.text) <= 64 and chunk.metadata.text_as_html for chunk in chunks)
    assert caption in chunks[0].metadata.text_as_html
    assert all("<caption" not in chunk.metadata.text_as_html for chunk in chunks[1:])
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize("max_characters", [50, 80])
@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("12<b>34</b>", "1234"),
        ("<p>12</p><p>34</p>", "12 34"),
        ('<input value="123">', "123"),
        ('<img alt="Yes">', "Yes"),
        ("two <b>words</b>", "two words"),
        ("<b>two</b> <i>words</i>", "two words"),
    ],
)
def test_split_filtered_rows_preserve_semantic_cell_values(chunker, max_characters, cell, expected):
    html = "<table>" + f"<tr><td>{cell}</td><template>hidden</template></tr>" * 40 + "</table>"
    table = Table(
        " ".join([f"{expected} hidden"] * 40), metadata=ElementMetadata(text_as_html=html)
    )
    source = copy.deepcopy(table.to_dict())

    chunks = chunker([table], max_characters=max_characters, repeat_table_headers=False)

    assert len(chunks) > 1
    assert " ".join(chunk.text for chunk in chunks) == " ".join([expected] * 40)
    assert all(chunk.metadata.text_as_html for chunk in chunks)
    assert all(len(chunk.text) <= max_characters for chunk in chunks)
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title])
@pytest.mark.parametrize(
    "non_cell",
    [
        "<template>{payload}</template>",
        "<script>{payload}</script>",
        "<!-- {payload} -->",
        "<?layout {payload}?>",
    ],
)
def test_repeated_headers_do_not_restore_ignored_source_nodes(chunker, non_cell: str):
    payload = "HIDDEN" * 10
    rows = [f"row{i} alpha beta gamma delta epsilon" for i in range(8)]
    html = (
        '<table><thead><tr data-row="original">'
        '<th scope="col" class="measure" data-label="primary"><b>Header Amount</b></th>'
        + non_cell.format(payload=payload)
        + "</tr></thead><tbody>"
        + "".join(f"<tr><td>{row}</td></tr>" for row in rows)
        + "</tbody></table>"
    )
    table = Table("Header Amount " + " ".join(rows), metadata=ElementMetadata(text_as_html=html))
    source = copy.deepcopy(table.to_dict())
    source_header = next(HtmlTable.from_html_text(html).iter_rows()).source_html
    assert source_header is not None
    assert payload not in source_header

    chunks = chunker([table], max_characters=100)

    assert len(chunks) > 1
    assert table.to_dict() == source
    assert all(chunk.metadata.orig_elements[0].to_dict() == source for chunk in chunks)
    for chunk in chunks[1:]:
        assert chunk.text.startswith("Header Amount ")
        root = fragment_fromstring(chunk.metadata.text_as_html)
        (header,) = root.xpath("./thead/tr/th")
        assert header.get("scope") == "col"
        assert header.get("class") == "measure"
        assert header.get("data-label") == "primary"
        assert header.xpath("./b/text()") == ["Header Amount"]
        assert header.getparent().get("data-row") == "original"
        assert payload not in chunk.metadata.text_as_html
        assert not root.xpath(
            ".//template | .//script | .//comment() | .//processing-instruction()"
        )
    assert all(payload not in chunk.metadata.text_as_html for chunk in chunks)
