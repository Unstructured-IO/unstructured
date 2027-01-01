import io

import docx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn

from unstructured.partition.docx import partition_docx


def _sym(font: str, char: str):
    sym = OxmlElement("w:sym")
    sym.set(qn("w:font"), font)
    sym.set(qn("w:char"), char)
    return sym


def _partition(document):
    file = io.BytesIO()
    document.save(file)
    return partition_docx(file=file, languages=["eng"])


@pytest.mark.parametrize(
    ("font", "char", "expected"),
    [
        ("Symbol", "F06D", "μ"),
        ("Symbol", "006D", "μ"),
        ("Symbol MT", "006D", "μ"),
        ("SymbolMT", "F06D", "μ"),
        ("Symbol", "F057", "Ω"),
        ("Symbol", "F07E", "∼"),
        ("Symbol", "F0A3", "≤"),
        ("Symbol", "F0B0", "°"),
        ("Symbol", "F0B1", "±"),
        ("Symbol", "F0B3", "≥"),
        ("Symbol", "F0EF", "⎪"),
        ("Symbol", "F0F2", "∫"),
        ("Symbol", "F0FE", "⎭"),
        ("Wingdings", "F04A", "☺"),
        ("Wingdings", "F095", "❿"),
        ("Wingdings", "F0A8", "☐"),
        ("Wingdings", "F0E0", "→"),
        ("Wingdings", "F0F3", "⬄"),
        ("Wingdings", "F0FC", "✓"),
        ("Wingdings", "F0FE", "☑"),
        ("Wingdings 2", "F052", "☑"),
        ("Wingdings 2", "F0A3", "☐"),
        ("Times New Roman", "2264", "≤"),
    ],
)
def test_inserted_symbol_is_in_the_text(font: str, char: str, expected: str):
    document = docx.Document()
    run = document.add_paragraph().add_run("about 5 ")
    run._r.append(_sym(font, char))
    run.add_text(" more")

    assert [e.text for e in _partition(document)] == [f"about 5 {expected} more"]


@pytest.mark.parametrize(
    ("font", "char"),
    [
        ("Wingdings", "F051"),
        ("Webdings", "0061"),
        ("ZapfDingbats", "0033"),
        ("ZapfDingbats", "F033"),
        ("ITC Zapf Dingbats", "0033"),
        ("Dingbats", "0033"),
        ("Arial", "F0B0"),
        ("Symbol", "F0F0"),
        ("X", ""),
        ("X", "-001"),
    ],
)
def test_symbol_without_a_known_character_is_left_out(font: str, char: str):
    document = docx.Document()
    document.add_paragraph("before")._p.append(OxmlElement("w:r"))
    document.paragraphs[0].runs[-1]._r.append(_sym(font, char))

    assert [e.text for e in _partition(document)] == ["before"]


@pytest.mark.parametrize("char", ["0033", "F033"])
def test_symbol_of_a_font_that_the_font_table_declares_as_a_symbol_font(char: str):
    document = docx.Document()
    rels = document.part.rels.values()
    font_table = next(rel.target_part for rel in rels if rel.reltype == RT.FONT_TABLE)
    fonts = b'<w:font w:name="My Signs"><w:charset w:val="02"/></w:font></w:fonts>'
    font_table._blob = font_table.blob.replace(b"</w:fonts>", fonts)
    run = document.add_paragraph().add_run("before")
    run._r.append(_sym("My Signs", char))
    run._r.append(_sym("Times New Roman", "2264"))

    assert [e.text for e in _partition(document)] == ["before≤"]


def test_boxes_that_look_different_stay_different():
    document = docx.Document()
    run = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0].add_run()
    for font, char in [
        ("Wingdings 2", "F051"),
        ("Wingdings 2", "F053"),
        ("Wingdings 2", "F054"),
        ("Wingdings", "F078"),
    ]:
        run._r.append(_sym(font, char))

    [table] = _partition(document)

    assert table.text == "🗵⮽☒⌧"
    assert "🗵⮽☒⌧" in table.metadata.text_as_html


@pytest.mark.parametrize("location", ["table", "header", "footer"])
def test_inserted_symbol_outside_the_body(location: str):
    document = docx.Document()
    if location == "table":
        paragraph = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    else:
        paragraph = getattr(document.sections[0], location).paragraphs[0]
    paragraph.add_run("Approved ")._r.append(_sym("Wingdings", "F0FE"))

    elements = _partition(document)

    assert [e.text for e in elements] == ["Approved ☑"]
    if location == "table":
        assert "Approved ☑" in elements[0].metadata.text_as_html


def test_inserted_symbol_in_an_equation():
    document = docx.Document()
    math, run = OxmlElement("m:oMath"), OxmlElement("m:r")
    run.append(_sym("Symbol", "F061"))
    math.append(run)
    document.add_paragraph("angle ")._p.append(math)

    assert [e.text for e in _partition(document)] == ["angle α"]


@pytest.mark.parametrize("change", ["del", "moveFrom"])
def test_symbol_deleted_with_track_changes_stays_out_of_an_inline_text_box(change: str):
    document = docx.Document()
    run = document.add_paragraph("before ").add_run()
    run._r.append(
        parse_xml(
            f"<w:drawing {nsdecls('w', 'wp', 'a')}"
            ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
            "<wp:inline><a:graphic><a:graphicData><wps:wsp><wps:txbx><w:txbxContent><w:p>"
            f'<w:{change} w:id="1" w:author="a">'
            '<w:r><w:sym w:font="Wingdings" w:char="F0A8"/></w:r>'
            f"</w:{change}>"
            '<w:r><w:sym w:font="Wingdings" w:char="F0FE"/>'
            '<w:t xml:space="preserve"> yes</w:t></w:r>'
            "</w:p></w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic></wp:inline>"
            "</w:drawing>"
        )
    )

    assert [e.text for e in _partition(document)] == ["before ☑ yes"]
