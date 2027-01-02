"""Native DOCX note parts, references, and part-local relationships."""

from io import BytesIO

import docx
import pytest
from docx.opc.constants import CONTENT_TYPE as CT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from unstructured.partition.docx import partition_docx
from unstructured.staging.base import elements_from_dicts


def add_reference(paragraph, kind, note_id):
    run = paragraph.add_run()
    run._r.append(parse_xml(f'<w:{kind}Reference {nsdecls("w")} w:id="{note_id}"/>'))


def add_notes(document, kind):
    plural = f"{kind}s"
    content_type = CT.WML_FOOTNOTES if kind == "footnote" else CT.WML_ENDNOTES
    relationship = RT.FOOTNOTES if kind == "footnote" else RT.ENDNOTES
    xml = (
        f"<w:{plural} {nsdecls('w', 'r')}>"
        f'<w:{kind} w:id="-1" w:type="separator"><w:p><w:r>'
        f"<w:t>Separator must not leak</w:t></w:r></w:p></w:{kind}>"
        f'<w:{kind} w:id="0" w:type="continuationSeparator"><w:p><w:r>'
        f"<w:t>Continuation must not leak</w:t></w:r></w:p></w:{kind}>"
        f'<w:{kind} w:id="99"><w:p><w:r>'
        f"<w:t>Unreferenced note must not leak</w:t></w:r></w:p></w:{kind}>"
        f'<w:{kind} w:id="2"><w:p><w:r><w:t>Second {kind}.</w:t></w:r></w:p>'
        '<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="3000"/><w:gridCol w:w="3000"/>'
        "</w:tblGrid><w:tr><w:tc><w:p><w:r><w:t>Evidence</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Confirmed</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        f"</w:{kind}>"
        f'<w:{kind} w:id="1"><w:p><w:r><w:rPr><w:b/></w:rPr><w:{kind}Ref/>'
        f"<w:t>First {kind}.</w:t></w:r></w:p>"
        '<w:p><w:hyperlink r:id="rId1"><w:r><w:t>Reference link</w:t></w:r>'
        f"</w:hyperlink></w:p></w:{kind}>"
        f"</w:{plural}>"
    )
    part = Part(PackURI(f"/word/{plural}.xml"), content_type, xml.encode(), document.part.package)
    part.relate_to(f"https://example.test/{kind}/source", RT.HYPERLINK, is_external=True)
    document.part.relate_to(part, relationship)
    return part


def note_document(kind, *, table_reference=False, sectionless=False, blank_anchor=False):
    document = docx.Document()
    first = document.add_paragraph(
        "" if blank_anchor else "An initial paragraph with supporting evidence."
    )
    add_reference(first, kind, 1)
    second = (
        document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
        if table_reference
        else document.add_paragraph()
    )
    second.add_run("A second paragraph describes the result.")
    add_reference(second, kind, 2)
    repeated = document.add_paragraph("A repeated reference should not duplicate its note.")
    add_reference(repeated, kind, 1)
    # Corrupt/missing note references should not drop surrounding document text.
    add_reference(repeated, kind, 404)
    add_reference(repeated, kind, -1)
    add_notes(document, kind)
    if sectionless:
        document._element.body.remove(document._element.body.sectPr)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
@pytest.mark.parametrize("source", ["file", "filename"])
def test_referenced_notes_preserve_content_structure_and_relationships(kind, source, tmp_path):
    payload = note_document(kind)
    path = tmp_path / "notes.docx"
    path.write_bytes(payload)
    kwargs = {"filename": str(path)} if source == "filename" else {"file": BytesIO(payload)}

    elements = partition_docx(**kwargs, languages=["eng"])

    assert [element.text for element in elements] == [
        "An initial paragraph with supporting evidence.",
        f"First {kind}.",
        "Reference link",
        "A second paragraph describes the result.",
        f"Second {kind}.",
        "Evidence Confirmed",
        "A repeated reference should not duplicate its note.",
    ]
    assert [elements[i].category for i in (1, 2, 4, 5)] == ["Footer", "Footer", "Footer", "Table"]
    assert elements[1].metadata.emphasized_text_contents == [f"First {kind}."]
    assert elements[2].metadata.link_urls == [f"https://example.test/{kind}/source"]
    assert elements[5].metadata.text_as_html is not None
    for child, parent in ((1, 0), (2, 0), (4, 3), (5, 3)):
        assert elements[child].metadata.parent_id == elements[parent].id
        assert elements[child].metadata.header_footer_type == kind
    assert [
        element.to_dict() for element in elements_from_dicts([e.to_dict() for e in elements])
    ] == [element.to_dict() for element in elements]
    assert path.read_bytes() == payload


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_note_references_inside_tables_follow_the_containing_table(kind):
    elements = partition_docx(
        file=BytesIO(note_document(kind, table_reference=True)), languages=["eng"]
    )

    assert elements[3].category == "Table"
    assert elements[4].text == f"Second {kind}."
    assert elements[4].metadata.parent_id == elements[3].id
    assert elements[5].metadata.parent_id == elements[3].id


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_notes_are_available_in_sectionless_documents(kind):
    elements = partition_docx(
        file=BytesIO(note_document(kind, sectionless=True)), languages=["eng"]
    )

    assert elements[1].text == f"First {kind}."
    assert elements[1].metadata.parent_id == elements[0].id


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_reference_only_paragraph_does_not_drop_the_note(kind):
    elements = partition_docx(
        file=BytesIO(note_document(kind, blank_anchor=True)), languages=["eng"]
    )

    assert elements[0].text == f"First {kind}."
    assert elements[0].metadata.parent_id is None


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_notes_can_be_disabled_without_changing_body_text(kind):
    elements = partition_docx(
        file=BytesIO(note_document(kind)), include_notes=False, languages=["eng"]
    )

    assert [element.text for element in elements] == [
        "An initial paragraph with supporting evidence.",
        "A second paragraph describes the result.",
        "A repeated reference should not duplicate its note.",
    ]


def test_footnotes_and_endnotes_with_the_same_id_are_distinct():
    document = docx.Document()
    paragraph = document.add_paragraph("This paragraph has two independent notes.")
    for kind in ("footnote", "endnote"):
        add_reference(paragraph, kind, 1)
        add_notes(document, kind)
    output = BytesIO()
    document.save(output)

    elements = partition_docx(file=BytesIO(output.getvalue()), languages=["eng"])

    assert [element.text for element in elements] == [
        "This paragraph has two independent notes.",
        "First footnote.",
        "Reference link",
        "First endnote.",
        "Reference link",
    ]
    assert {element.metadata.parent_id for element in elements[1:]} == {elements[0].id}


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
@pytest.mark.parametrize("revision", ["del", "moveFrom"])
def test_deleted_references_do_not_reintroduce_discarded_notes(kind, revision):
    document = docx.Document()
    paragraph = document.add_paragraph("Only the surviving body text is visible.")
    paragraph._p.append(
        parse_xml(
            f'<w:{revision} {nsdecls("w")} w:id="1" w:author="Editor">'
            f'<w:r><w:{kind}Reference w:id="1"/></w:r></w:{revision}>'
        )
    )
    add_notes(document, kind)
    output = BytesIO()
    document.save(output)

    elements = partition_docx(file=BytesIO(output.getvalue()), languages=["eng"])

    assert [element.text for element in elements] == ["Only the surviving body text is visible."]


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_malformed_optional_note_part_keeps_body_text(kind, caplog):
    document = docx.Document()
    paragraph = document.add_paragraph("The body remains readable.")
    add_reference(paragraph, kind, 1)
    content_type = CT.WML_FOOTNOTES if kind == "footnote" else CT.WML_ENDNOTES
    relationship = RT.FOOTNOTES if kind == "footnote" else RT.ENDNOTES
    part = Part(PackURI(f"/word/{kind}s.xml"), content_type, b"<broken", document.part.package)
    document.part.relate_to(part, relationship)
    output = BytesIO()
    document.save(output)

    elements = partition_docx(file=BytesIO(output.getvalue()), languages=["eng"])

    assert [element.text for element in elements] == ["The body remains readable."]
    assert f"Skipping malformed DOCX {kind} part" in caplog.text


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_note_tables_respect_infer_table_structure(kind):
    elements = partition_docx(
        file=BytesIO(note_document(kind)), infer_table_structure=False, languages=["eng"]
    )

    assert elements[5].text == "Evidence Confirmed"
    assert elements[5].category == "Table"
    assert elements[5].metadata.text_as_html is None


def test_dangling_note_link_skips_the_whole_note_and_keeps_body():
    document = docx.Document()
    add_reference(document.add_paragraph("First body paragraph."), "footnote", 1)
    document.add_paragraph("Last body paragraph.")
    part = add_notes(document, "footnote")
    part._blob = part.blob.replace(b'r:id="rId1"', b'r:id="missing"')
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    assert [e.text for e in elements] == ["First body paragraph.", "Last body paragraph."]


def test_note_does_not_pop_a_parent_list_item():
    from unstructured.documents.elements import ElementMetadata, Footer, ListItem
    from unstructured.partition.common.metadata import set_element_hierarchy

    parent = ListItem("Parent", element_id="parent", metadata=ElementMetadata(category_depth=0))
    note = Footer(
        "Reference", metadata=ElementMetadata(header_footer_type="footnote", parent_id=parent.id)
    )
    child = ListItem("Child", metadata=ElementMetadata(category_depth=1))
    set_element_hierarchy([parent, note, child])
    assert child.metadata.parent_id == note.metadata.parent_id == parent.id


def test_numbered_note_table_does_not_advance_body_list():
    document = docx.Document()
    numbering = '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="5"/></w:numPr></w:pPr>'
    for text in ("First item", "Second item"):
        paragraph = document.add_paragraph(text)
        paragraph._p.insert(0, parse_xml(numbering.replace("<w:pPr>", f"<w:pPr {nsdecls('w')}>")))
        if text == "First item":
            add_reference(paragraph, "footnote", 2)
    part = add_notes(document, "footnote")
    part._blob = part.blob.replace(b"<w:tc><w:p>", b"<w:tc><w:p>" + numbering.encode())
    stream = BytesIO()
    document.save(stream)
    payload = stream.getvalue()

    def body(notes):
        elements = partition_docx(file=BytesIO(payload), include_notes=notes, languages=["eng"])
        return [e.text for e in elements if not e.metadata.header_footer_type]

    assert body(True) == body(False)
    elements = partition_docx(file=BytesIO(payload), languages=["eng"])
    table = next(e for e in elements if "Evidence" in e.text)
    assert table.text == "1. Evidence 2. Confirmed"
    assert "<td>1. Evidence</td><td>2. Confirmed</td>" in table.metadata.text_as_html


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_note_keeps_ruby_base_and_uncached_checkbox(kind):
    document = docx.Document()
    add_reference(document.add_paragraph("Body paragraph."), kind, 1)
    part = add_notes(document, kind)
    part._blob = part.blob.replace(
        b"<w:t>First " + kind.encode() + b".</w:t>",
        b"<w:ruby><w:rubyBase><w:r><w:t>Base</w:t></w:r></w:rubyBase></w:ruby>"
        b'</w:r><w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:checkBox>'
        b"<w:checked/></w:checkBox></w:ffData></w:fldChar></w:r>"
        b"<w:r><w:instrText> FORMCHECKBOX </w:instrText></w:r>"
        b'<w:r><w:fldChar w:fldCharType="end"/>',
    )
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    assert "Base☒" in [element.text for element in elements]


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_note_preprocessing_matches_body(kind):
    document = docx.Document()
    paragraph = document.add_paragraph("Body paragraph.")
    add_reference(paragraph, kind, 1)
    paragraph.runs[-1].font.strike = True
    add_reference(paragraph, kind, 2)
    part = add_notes(document, kind)
    struck = b"<w:r><w:rPr><w:strike/></w:rPr><w:t>Removed</w:t></w:r>"
    part._blob = (
        part.blob.replace(b"<w:r><w:t>Evidence", struck + b"<w:r><w:t>Evidence")
        .replace(
            b"<w:tr>",
            b"<w:tr><w:trPr><w:del/></w:trPr><w:tc><w:p/></w:tc></w:tr><w:tr>",
        )
        .replace(
            b"<w:tbl>",
            b'<w:p><w:fldSimple w:instr="HYPERLINK &quot;https://example.test/field&quot;">'
            b"<w:r><w:t>Field link</w:t></w:r></w:fldSimple></w:p><w:tbl>",
        )
    )
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"], skip_strikethrough=True)
    assert not any("Removed" in e.text or f"First {kind}" in e.text for e in elements)
    link = next(e for e in elements if e.text == "Field link")
    assert link.metadata.link_urls == ["https://example.test/field"]
    table = next(e for e in elements if "Evidence" in e.text)
    assert "Removed" not in table.metadata.text_as_html
    assert table.metadata.text_as_html.count("<tr") == 1


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_notes_render_equations_and_numbered_paragraphs(kind):
    document = docx.Document()
    add_reference(document.add_paragraph("Body"), kind, 2)
    part = add_notes(document, kind)
    number = b'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="5"/></w:numPr></w:pPr>'
    equation = f"<m:oMath {nsdecls('m')}><m:r><m:t>x</m:t></m:r></m:oMath>".encode()
    display = f"<m:oMathPara {nsdecls('m')}>".encode() + equation + b"</m:oMathPara>"
    paragraph = b"<w:p>" + number + b"<w:r><w:t>Step</w:t></w:r></w:p>"
    part._blob = part.blob.replace(
        b"<w:tbl>",
        b"<w:p><w:r><w:t>Inline:</w:t></w:r>"
        + equation
        + b"</w:p><w:p>"
        + display
        + b"</w:p>"
        + paragraph * 2
        + b"<w:tbl>",
    ).replace(b"<w:t>Evidence</w:t></w:r>", b"<w:t>Evidence</w:t></w:r>" + equation)
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    notes = [e.text for e in elements if e.metadata.header_footer_type == kind]
    assert notes[1:5] == ["Inline:x", "x", "1. Step", "2. Step"]
    assert "Evidencex" in notes[-1]


@pytest.mark.parametrize("malformed", [False, True])
def test_note_table_does_not_spend_body_html_budget(monkeypatch, malformed):
    monkeypatch.setenv("DOCX_TABLE_MAX_CELLS", "2")
    document = docx.Document()
    add_reference(document.add_paragraph("Body"), "footnote", 2)
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Later body table"
    part = add_notes(document, "footnote")
    if malformed:
        part._blob = part.blob.replace(
            b"</w:tbl>",
            b'</w:tbl><w:p><w:hyperlink r:id="missing"><w:r><w:t>Broken link</w:t>'
            b"</w:r></w:hyperlink></w:p>",
        )
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    notes = [e for e in elements if e.metadata.header_footer_type == "footnote"]
    if malformed:
        assert not notes
    else:
        assert "Evidence" in notes[-1].metadata.text_as_html
    body = next(e for e in elements if e.text == "Later body table")
    assert "Later body table" in body.metadata.text_as_html


def test_note_tables_share_one_html_budget_across_notes(monkeypatch):
    monkeypatch.setenv("DOCX_TABLE_MAX_CELLS", "2")
    document = docx.Document()
    for kind in ("footnote", "endnote"):
        add_reference(document.add_paragraph("Body"), kind, 2)
        add_notes(document, kind)
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    first, second = [e for e in elements if "Evidence" in e.text]
    assert "Evidence" in first.metadata.text_as_html
    assert second.metadata.text_as_html is None


@pytest.mark.parametrize("kind", ["footnote", "endnote"])
def test_empty_numbered_note_paragraph_advances_counter(kind):
    document = docx.Document()
    add_reference(document.add_paragraph("Body"), kind, 2)
    part = add_notes(document, kind)
    number = b'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="5"/></w:numPr></w:pPr>'
    item = b"<w:p>" + number + b"<w:r><w:t>Step</w:t></w:r></w:p>"
    part._blob = part.blob.replace(
        b"<w:tbl>", item + b"<w:p>" + number + b"</w:p>" + item + b"<w:tbl>"
    )
    stream = BytesIO()
    document.save(stream)
    elements = partition_docx(file=stream, languages=["eng"])
    notes = [e.text for e in elements if e.metadata.header_footer_type == kind]
    assert notes[1:3] == ["1. Step", "3. Step"]
