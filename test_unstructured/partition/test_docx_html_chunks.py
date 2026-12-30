from io import BytesIO

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml.html import fragment_fromstring

from unstructured.documents.elements import ElementMetadata, NarrativeText, Table, Title
from unstructured.partition.docx import partition_docx
from unstructured.partition.html import partition_html
from unstructured.staging.base import elements_from_dicts, elements_to_dicts

HTML = """<html><body><h1>Imported section</h1>
<p>Detailed café information with <b>strong evidence</b> and
<a href="https://example.com/source">source material</a>.</p>
<table><tr><th>Region</th><th>Count</th></tr><tr><td>West</td><td>7</td></tr></table>
</body></html>"""


def document_with_chunk(
    *,
    encoding="utf-8",
    content_type="text/html",
    sectionless=False,
    kind="internal",
    repeated=False,
    html=None,
    page_break=False,
    deleted=False,
):
    document = Document()
    before = document.add_paragraph("Before imported content")
    if page_break:
        before.runs[0]._r.append(OxmlElement("w:lastRenderedPageBreak"))
    if kind == "external":
        relation_id = document.part.relate_to(
            "https://example.invalid/chunk.html", RT.A_F_CHUNK, is_external=True
        )
    else:
        part = Part(
            PackURI("/word/chunks/import.html"),
            content_type,
            HTML.encode(encoding) if html is None else html,
            document.part.package,
        )
        relation_id = document.part.relate_to(
            part, RT.HYPERLINK if kind == "wrong-type" else RT.A_F_CHUNK
        )
    chunk = OxmlElement("w:altChunk")
    chunk.set(qn("r:id"), "missing" if kind == "missing" else relation_id)
    if deleted:
        wrapper = OxmlElement("w:del")
        wrapper.append(chunk)
        chunk = wrapper
    document.element.body.insert(len(document.element.body) - 1, chunk)
    document.add_paragraph("After imported content")
    for _ in range(repeated):
        repeated_chunk = OxmlElement("w:altChunk")
        repeated_chunk.set(qn("r:id"), relation_id)
        document.element.body.insert(len(document.element.body) - 1, repeated_chunk)
    if sectionless:
        document.element.body.remove(document.element.body.sectPr)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.mark.parametrize("source", ["file", "filename"])
@pytest.mark.parametrize("sectionless", [False, True])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_internal_html_imports_preserve_document_order_and_content(
    tmp_path, source, sectionless, encoding
):
    payload = document_with_chunk(sectionless=sectionless, encoding=encoding)
    path = tmp_path / "imported.docx"
    path.write_bytes(payload)
    file = BytesIO(payload)
    kwargs = {"file": file} if source == "file" else {"filename": str(path)}

    elements = partition_docx(**kwargs, metadata_filename="report.docx", languages=["eng"])

    assert len(elements) == 5
    assert elements[0].text == "Before imported content"
    assert elements[-1].text == "After imported content"
    title, paragraph, table = elements[1:4]
    assert isinstance(title, Title)
    assert title.text == "Imported section"
    assert "café information" in paragraph.text
    assert paragraph.metadata.link_urls == ["https://example.com/source"]
    assert paragraph.metadata.emphasized_text_contents == ["strong evidence"]
    assert isinstance(table, Table)
    assert "West" in table.text
    assert "<table>" in table.metadata.text_as_html
    assert all(element.metadata.filename == "report.docx" for element in elements)
    assert all(element.metadata.page_number is None for element in elements)
    assert all(
        element.metadata.filetype.endswith("wordprocessingml.document") for element in elements
    )
    assert elements_from_dicts(elements_to_dicts(elements)) == elements
    assert path.read_bytes() == payload
    assert file.getvalue() == payload


@pytest.mark.parametrize("source", ["file", "filename"])
@pytest.mark.parametrize("metadata_filename", [None, "report.docx"])
@pytest.mark.parametrize("chunking_strategy", [None, "basic", "by_title"])
def test_imported_source_paths_match_native_metadata_before_and_after_chunking(
    tmp_path, source, metadata_filename, chunking_strategy
):
    """Keep imported and native source paths aligned through metadata overrides and chunking."""
    payload = document_with_chunk()
    path = tmp_path / "incoming" / "source.docx"
    path.parent.mkdir()
    path.write_bytes(payload)
    kwargs = {"file": BytesIO(payload)} if source == "file" else {"filename": str(path)}

    elements = partition_docx(
        **kwargs,
        metadata_filename=metadata_filename,
        chunking_strategy=chunking_strategy,
        include_orig_elements=True,
        max_characters=5000,
        languages=["eng"],
    )

    source_filename = path.name if source == "filename" else None
    source_directory = str(path.parent) if source == "filename" else None
    assert elements
    assert {
        (element.metadata.filename, element.metadata.file_directory) for element in elements
    } == {(metadata_filename or source_filename, source_directory)}

    if chunking_strategy is None:
        source_elements = elements
        expected_filename = metadata_filename or source_filename
    else:
        assert all(element.metadata.orig_elements for element in elements)
        source_elements = [
            original for element in elements for original in element.metadata.orig_elements or []
        ]
        expected_filename = source_filename

    native_texts = {"Before imported content", "After imported content"}
    native = [element for element in source_elements if element.text in native_texts]
    imported = [element for element in source_elements if element.text not in native_texts]
    assert len(native) == 2
    assert len(imported) == 3
    for group in (native, imported):
        assert {
            (element.metadata.filename, element.metadata.file_directory) for element in group
        } == {(expected_filename, source_directory)}


@pytest.mark.parametrize(("page_break", "expected_page"), [(False, None), (True, 10)])
def test_imported_source_metadata_clears_unavailable_fields_without_mutating_cache(
    page_break, expected_page, mocker
):
    """Clear unavailable DOCX fields on each copy while retaining imported metadata."""
    imported = NarrativeText(
        "Imported fixture content.",
        metadata=ElementMetadata(
            filename="embedded/import.html",
            page_number=99,
            link_urls=["https://example.com/source"],
        ),
    )
    original_metadata = imported.metadata.to_dict()
    mocker.patch(
        "unstructured.partition.docx._DocxPartitioner._parse_alt_chunk",
        return_value=(imported,),
    )

    elements = partition_docx(
        file=BytesIO(document_with_chunk(page_break=page_break)),
        starting_page_number=9,
        languages=["eng"],
    )
    actual = next(element for element in elements if element.text == imported.text)

    assert actual is not imported
    assert actual.metadata is not imported.metadata
    assert actual.metadata.filename is None
    assert actual.metadata.file_directory is None
    assert actual.metadata.page_number == expected_page
    assert actual.metadata.link_urls == ["https://example.com/source"]
    assert imported.metadata.to_dict() == original_metadata


@pytest.mark.parametrize("infer_table_structure", [False, True])
def test_chunk_tables_follow_docx_table_structure_setting(infer_table_structure):
    elements = partition_docx(
        file=BytesIO(document_with_chunk()),
        infer_table_structure=infer_table_structure,
        languages=["eng"],
    )
    table = next(element for element in elements if isinstance(element, Table))

    assert (table.metadata.text_as_html is not None) is infer_table_structure
    assert "Region" in table.text


def test_html_imports_can_be_disabled():
    elements = partition_docx(
        file=BytesIO(document_with_chunk()), include_alt_chunks=False, languages=["eng"]
    )

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]


@pytest.mark.parametrize("kind", ["external", "missing", "wrong-type", "unsupported"])
def test_unreadable_imports_do_not_fetch_urls_or_discard_main_document(kind, monkeypatch):
    def reject_network(*args, **kwargs):
        pytest.fail("embedded document extraction must not make a request")

    monkeypatch.setattr("requests.sessions.Session.request", reject_network)
    payload = document_with_chunk(
        kind=kind, content_type="application/rtf" if kind == "unsupported" else "text/html"
    )

    elements = partition_docx(file=BytesIO(payload), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]


def test_repeated_references_are_inserted_at_each_anchor_with_independent_hierarchy():
    elements = partition_docx(file=BytesIO(document_with_chunk(repeated=True)), languages=["eng"])

    assert [element.text for element in elements if isinstance(element, Title)].count(
        "Imported section"
    ) == 2
    first_title, second_title = [
        element for element in elements if element.text == "Imported section"
    ]
    paragraphs = [element for element in elements if "café information" in element.text]
    assert [element.metadata.parent_id for element in paragraphs] == [
        first_title.id,
        second_title.id,
    ]


def test_xhtml_parts_are_read_as_html_content():
    elements = partition_docx(
        file=BytesIO(document_with_chunk(content_type="application/xhtml+xml")), languages=["eng"]
    )

    assert any(element.text == "Imported section" for element in elements)


@pytest.mark.parametrize(
    "html", [b"", b" \n\t", b"<!-- omitted -->", b"<!DOCTYPE html><!-- omitted -->"]
)
def test_empty_imports_leave_the_surrounding_body_readable(html):
    elements = partition_docx(file=BytesIO(document_with_chunk(html=html)), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]


def test_deleted_import_anchors_are_not_extracted():
    elements = partition_docx(file=BytesIO(document_with_chunk(deleted=True)), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]


def test_imported_elements_use_the_page_number_at_their_anchor():
    elements = partition_docx(
        file=BytesIO(document_with_chunk(page_break=True)),
        starting_page_number=9,
        languages=["eng"],
    )

    imported = [
        element
        for element in elements
        if element.text not in ("", "Before imported content", "After imported content")
    ]
    assert len(imported) == 3
    assert all(element.metadata.page_number == 10 for element in imported)
    assert elements[0].metadata.page_number == 9


def test_imports_keep_body_content_before_inside_and_after_main():
    payload = document_with_chunk(
        html=b"<body><p>Before main</p><main><p>Inside main</p></main><p>After main</p></body>"
    )

    elements = partition_docx(file=BytesIO(payload), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "Before main",
        "Inside main",
        "After main",
        "After imported content",
    ]


def test_imported_tables_keep_spans_and_rows_fully_covered_by_a_span():
    payload = document_with_chunk(
        html=(
            b'<table><thead><tr><th colspan="2" onclick="alert(1)">Region</th></tr></thead>'
            b'<tbody><tr><th rowspan="2">West</th><td>7</td></tr><tr><td>8</td></tr>'
            b'<tr><td colspan="2" rowspan="2">Shared</td></tr><tr></tr></tbody></table>'
        )
    )

    elements = partition_docx(file=BytesIO(payload), languages=["eng"])
    table = next(element for element in elements if isinstance(element, Table))

    assert table.metadata.text_as_html == (
        '<table><thead><tr><th colspan="2">Region</th></tr></thead>'
        '<tbody><tr><th rowspan="2">West</th><td>7</td></tr><tr><td>8</td></tr>'
        '<tr><td colspan="2" rowspan="2">Shared</td></tr><tr></tr></tbody></table>'
    )


@pytest.mark.parametrize("entry_point", ["html", "docx"])
@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize("max_characters", [150, 1000])
def test_table_chunks_bound_zero_rowspans_to_their_original_row_groups(
    entry_point, chunking_strategy, max_characters
):
    html = (
        '<table><thead><tr><th rowspan="0">Heading</th><th>Value</th></tr></thead>'
        '<tbody><tr><td rowspan="0">First</td><td><img alt="Yes"/></td></tr>'
        "<tr><td>12</td></tr></tbody>"
        '<tbody><tr><td rowspan="0">Second</td><td>21</td></tr>'
        "<tr><td>22</td></tr></tbody></table>"
    )
    kwargs = {"languages": ["eng"]}
    if entry_point == "html":
        partition = partition_html
        kwargs["text"] = html
    else:
        partition = partition_docx
        kwargs["include_image_alt_text"] = True
        kwargs["file"] = BytesIO(document_with_chunk(html=html.encode()))

    elements = partition(**kwargs)
    original = next(element for element in elements if isinstance(element, Table))
    assert 'rowspan="0"' in original.metadata.text_as_html
    assert "Yes" in original.text
    if entry_point == "docx":
        kwargs["file"].seek(0)
    chunks = partition(
        **kwargs,
        chunking_strategy=chunking_strategy,
        max_characters=max_characters,
        repeat_table_headers=False,
    )
    tables = [chunk for chunk in chunks if chunk.metadata.text_as_html]

    if max_characters == 1000:
        assert len(tables) == 1
    else:
        assert len(tables) > 1
    assert " ".join(table.text for table in tables).split() == [
        "Heading",
        "Value",
        "First",
        "Yes",
        "12",
        "Second",
        "21",
        "22",
    ]
    spans = {}
    for table in tables:
        tree = fragment_fromstring(table.metadata.text_as_html)
        assert not tree.xpath('.//*[@rowspan="0"]')
        for cell in tree.xpath("./tr/td"):
            if cell.text_content() in ("Heading", "First", "Second"):
                spans[cell.text_content()] = int(cell.get("rowspan", "1"))
        source_table = next(e for e in table.metadata.orig_elements if isinstance(e, Table))
        assert source_table.metadata.text_as_html == original.metadata.text_as_html
    assert spans == {"Heading": 1, "First": 2, "Second": 2}


@pytest.mark.parametrize("entry_point", ["html", "docx"])
@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize("max_characters", [180, 1000])
@pytest.mark.parametrize("positive_span_row", ["same", "later"])
def test_table_chunks_keep_mixed_zero_and_positive_spans_within_their_own_bounds(
    entry_point, chunking_strategy, max_characters, positive_span_row
):
    if positive_span_row == "same":
        body_rows = (
            '<tr><td rowspan="0">ZERO</td><td rowspan="3">LONG</td><td>first</td></tr>'
            "<tr><td>second</td></tr>"
        )
        expected_positive_span = 3
    else:
        body_rows = (
            '<tr><td rowspan="0">ZERO</td><td>first</td></tr>'
            '<tr><td rowspan="2">LONG</td><td>second</td></tr>'
        )
        expected_positive_span = 2
    html = (
        f"<table><tbody><tr><td>{'before ' * 10}</td></tr></tbody>"
        f"<tbody>{body_rows}</tbody><tbody><tr><td>TAIL</td></tr></tbody>"
        f"<tbody><tr><td>{'after ' * 10}</td></tr></tbody></table>"
    )
    kwargs = {"languages": ["eng"]}
    if entry_point == "html":
        partition = partition_html
        kwargs["text"] = html
    else:
        partition = partition_docx
        kwargs["file"] = BytesIO(document_with_chunk(html=html.encode()))

    elements = partition(**kwargs)
    original = next(element for element in elements if isinstance(element, Table))
    original_html = original.metadata.text_as_html
    assert 'rowspan="0"' in original_html
    if entry_point == "docx":
        kwargs["file"].seek(0)
    chunks = partition(
        **kwargs,
        chunking_strategy=chunking_strategy,
        max_characters=max_characters,
        repeat_table_headers=False,
    )
    tables = [chunk for chunk in chunks if chunk.metadata.text_as_html]

    assert (len(tables) == 1) is (max_characters == 1000)
    assert " ".join(table.text for table in tables).split() == original.text.split()
    mixed = next(table for table in tables if "ZERO" in table.text)
    tree = fragment_fromstring(mixed.metadata.text_as_html)
    zero = tree.xpath('./tr/td[text()="ZERO"]')[0]
    positive = tree.xpath('./tr/td[text()="LONG"]')[0]
    assert zero.get("rowspan") == "2", "a zero span ends at its original tbody boundary"
    assert positive.get("rowspan") == str(expected_positive_span), (
        "a finite span keeps its longer reach across the tbody boundary"
    )
    assert tree.xpath('./tr/td[text()="TAIL"]'), "the finite span's covered row stays in its chunk"
    assert not tree.xpath('.//*[@rowspan="0"]')
    for table in tables:
        source = next(
            element for element in table.metadata.orig_elements if isinstance(element, Table)
        )
        assert source.metadata.text_as_html == original_html


@pytest.mark.parametrize("entry_point", ["html", "docx"])
@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize(("rowspan", "group_header_rows"), [("0", 1), ("0", 2), ("3", 1)])
def test_repeated_headers_bound_zero_spans_to_their_original_row_groups(
    entry_point, chunking_strategy, rowspan, group_header_rows
):
    extra_header = "<tr><th>Detail</th></tr>" if group_header_rows == 2 else ""
    body_rows = "".join(f"<tr><td>{i:040d}</td><td>Value</td></tr>" for i in range(5))
    html = (
        f'<table><thead><tr><th rowspan="{rowspan}">Primary</th><th>Value</th></tr>'
        f"{extra_header}</thead><tbody><tr><th>Secondary</th><th>Units</th></tr>"
        f"{body_rows}</tbody></table>"
    )
    kwargs = {"languages": ["eng"]}
    if entry_point == "html":
        partition = partition_html
        kwargs["text"] = html
    else:
        partition = partition_docx
        kwargs["file"] = BytesIO(document_with_chunk(html=html.encode()))

    chunks = partition(**kwargs, chunking_strategy=chunking_strategy, max_characters=160)
    repeated = [chunk for chunk in chunks if chunk.metadata.num_carried_over_header_rows]

    assert repeated
    for chunk in repeated:
        assert chunk.metadata.num_carried_over_header_rows == group_header_rows + 1
        tree = fragment_fromstring(chunk.metadata.text_as_html)
        header_cell = tree.find("thead/tr/th")
        expected_span = group_header_rows if rowspan == "0" else group_header_rows + 1
        assert int(header_cell.get("rowspan", "1")) == expected_span
        assert not tree.xpath('.//*[@rowspan="0"]')
        assert [row.text_content() for row in tree.findall("thead/tr")][-1] == "SecondaryUnits"


def test_invalid_import_encoding_keeps_surrounding_document_content(caplog):
    payload = document_with_chunk(html=b"\xff\xfe\x00")

    elements = partition_docx(file=BytesIO(payload), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]
    assert "Skipping unreadable DOCX HTML import" in caplog.text


@pytest.mark.parametrize(
    "html", [b"", b"<!-- omitted -->", b"<style>" + b"a{color:red}" * 10_000 + b"</style>"]
)
def test_repeated_empty_imports_are_parsed_once_per_part(html, mocker):
    from unstructured.partition.html.partition import _HtmlPartitioner

    parse = mocker.spy(_HtmlPartitioner, "iter_elements")
    payload = document_with_chunk(html=html, repeated=20)

    elements = partition_docx(file=BytesIO(payload), languages=["eng"])

    assert [element.text for element in elements] == [
        "Before imported content",
        "After imported content",
    ]
    assert parse.call_count == 1


@pytest.mark.parametrize("unique_element_ids", [False, True])
def test_repeated_imports_have_independent_elements_metadata_and_anchor_pages(unique_element_ids):
    document = Document(BytesIO(document_with_chunk(repeated=True, page_break=True)))
    document.paragraphs[-1].runs[0]._r.append(OxmlElement("w:lastRenderedPageBreak"))
    output = BytesIO()
    document.save(output)

    elements = partition_docx(
        file=BytesIO(output.getvalue()),
        languages=["eng"],
        starting_page_number=9,
        unique_element_ids=unique_element_ids,
    )
    paragraphs = [element for element in elements if "café information" in element.text]
    first, second = paragraphs

    assert first is not second
    assert first.metadata is not second.metadata
    assert first.id != second.id
    assert [element.metadata.page_number for element in paragraphs] == [10, 11]
    first.metadata.link_urls.append("https://example.com/only-first")
    assert second.metadata.link_urls == ["https://example.com/source"]


@pytest.mark.parametrize("unique", [False, True])
def test_repeated_list_anchors_have_independent_ids(unique):
    payload = document_with_chunk(html=b"<ul><li>Item<p>More</p></li></ul>", repeated=True)
    elements = partition_docx(file=BytesIO(payload), unique_element_ids=unique, languages=["eng"])
    items = [e for e in elements if e.text == "Item"]
    children = [e for e in elements if e.text == "More"]
    assert len(items) == len(children) == 2
    assert items[0].id != items[1].id
    assert [child.metadata.parent_id for child in children] == [item.id for item in items]


def test_blank_zero_span_header_with_oversized_first_row():
    html = (
        '<table><thead><tr><th rowspan="0"></th><th></th></tr></thead><tbody><tr><td>'
        + "word " * 60
        + "</td><td>x</td></tr></tbody></table>"
    )
    chunks = partition_html(text=html, chunking_strategy="basic", max_characters=100)
    assert len(chunks) > 1
    assert sum(e.text.count("word") for e in chunks) == 60


@pytest.mark.parametrize(
    ("setting", "limit"),
    [
        ("DOCX_ALT_CHUNK_MAX_ELEMENTS", "1"),
        ("DOCX_ALT_CHUNK_MAX_CHARS", "20"),
    ],
)
def test_import_budget_charges_each_anchor(monkeypatch, caplog, setting, limit):
    monkeypatch.setenv(setting, limit)
    payload = document_with_chunk(
        content_type="Text/HTML; charset=utf-8", html=b"<p>Repeated import text</p>", repeated=2
    )
    elements = partition_docx(file=BytesIO(payload), languages=["eng"])
    assert [e.text for e in elements].count("Repeated import text") == 1
    assert caplog.text.count("Skipping DOCX altChunk exceeding") == 1


def test_oversized_imports_do_not_consume_the_budget_for_a_later_small_part(monkeypatch):
    monkeypatch.setenv("DOCX_ALT_CHUNK_MAX_ELEMENTS", "1")
    document = Document()
    for index, html in enumerate([b"<p>First</p><p>Second</p>"] * 3 + [b"<p>Small</p>"]):
        part = Part(
            PackURI(f"/word/chunks/import{index}.html"), "text/html", html, document.part.package
        )
        anchor = OxmlElement("w:altChunk")
        anchor.set(qn("r:id"), document.part.relate_to(part, RT.A_F_CHUNK))
        document.element.body.insert(-1, anchor)
    stream = BytesIO()
    document.save(stream)
    stream.seek(0)
    assert [e.text for e in partition_docx(file=stream, languages=["eng"])] == ["Small"]


def test_import_applies_strikethrough_option():
    payload = document_with_chunk(html=b"<p>Price <s>10</s> 12</p>")
    elements = partition_docx(file=BytesIO(payload), skip_strikethrough=True, languages=["eng"])
    assert "Price 12" in [" ".join(e.text.split()) for e in elements]


def test_import_byte_cap_precedes_parser(monkeypatch, mocker):
    monkeypatch.setenv("DOCX_ALT_CHUNK_MAX_BYTES", "8")
    parse = mocker.patch("unstructured.partition.html.partition._HtmlPartitioner.iter_elements")
    partition_docx(file=BytesIO(document_with_chunk()), languages=["eng"])
    parse.assert_not_called()


def test_recursive_import_keeps_surrounding_paragraphs(mocker):
    mocker.patch(
        "unstructured.partition.html.partition._HtmlPartitioner.iter_elements",
        side_effect=RecursionError,
    )
    elements = partition_docx(file=BytesIO(document_with_chunk()), languages=["eng"])
    assert [e.text for e in elements] == ["Before imported content", "After imported content"]


@pytest.mark.parametrize("enabled", [False, True])
def test_import_image_alt_text_in_standalone_and_table_images(enabled):
    html = (
        b'<img src="plot.png" alt="Chart">'
        b'<table><tr><td>Data</td><td><img src="cell.png" alt="Legend"></td></tr></table>'
    )
    elements = partition_docx(
        file=BytesIO(document_with_chunk(html=html)),
        include_image_alt_text=enabled,
        languages=["eng"],
    )
    table = next(e for e in elements if isinstance(e, Table))
    assert "Data" in table.text
    assert ("Legend" in table.text) is enabled
    assert any(e.text == "Chart" for e in elements) is enabled


def test_repeated_link_is_charged_for_its_destination(monkeypatch):
    url = "https://example.org/" + "a" * 1000
    monkeypatch.setenv("DOCX_ALT_CHUNK_MAX_CHARS", str(len(url) + 20))
    payload = document_with_chunk(html=f'<p><a href="{url}">Link</a></p>'.encode(), repeated=True)
    elements = partition_docx(file=BytesIO(payload), languages=["eng"])
    assert [e.metadata.link_urls for e in elements if e.text == "Link"] == [[url]]
