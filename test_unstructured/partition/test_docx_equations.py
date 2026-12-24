"""Equations in DOCX paragraphs, which python-docx does not read."""

from __future__ import annotations

import io

import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from unstructured.documents.elements import Text
from unstructured.partition.docx import partition_docx


def _run(text: str) -> str:
    return f"<m:r><m:t>{text}</m:t></m:r>"


def _arg(name: str, text: str) -> str:
    return f"<m:{name}>{_run(text)}</m:{name}>"


def _math(content: str, tag: str = "oMath"):
    return parse_xml(f"<m:{tag} {nsdecls('m', 'w')}>{content}</m:{tag}>")


def _partition(document):
    file = io.BytesIO()
    document.save(file)
    file.seek(0)
    return partition_docx(file=file)


_SQUARE = f"<m:sSup>{_arg('e', 'r')}{_arg('sup', '2')}</m:sSup>"


def test_partition_docx_keeps_an_inline_equation_in_its_sentence():
    document = docx.Document()
    paragraph = document.add_paragraph("The area is ")
    paragraph._p.append(_math(_run("A=π") + _SQUARE))
    paragraph.add_run(" where r is the radius.")

    elements = _partition(document)

    assert [e.text for e in elements] == ["The area is A=πr^{2} where r is the radius."]


def test_partition_docx_emits_the_equations_of_a_display_paragraph():
    document = docx.Document()
    equations = f"<m:oMath>{_run('a=b')}</m:oMath><m:oMath>{_run('c=d')}</m:oMath>"
    document.add_paragraph()._p.append(_math(equations, tag="oMathPara"))

    elements = _partition(document)

    assert elements == [Text("a=b\nc=d")]


def test_partition_docx_keeps_equations_in_tables_and_headers():
    document = docx.Document()
    cell = document.add_table(1, 2).cell(0, 0)
    cell.paragraphs[0]._p.append(_math(_SQUARE))
    document.sections[0].header.paragraphs[0]._p.append(_math(_run("x")))

    header, table = _partition(document)

    assert header.text == "x"
    assert table.text == "r^{2}"
    assert table.metadata.text_as_html == "<table><tr><td>r^{2}</td><td/></tr></table>"


def test_partition_docx_leaves_out_a_deleted_equation():
    document = docx.Document()
    paragraph = document.add_paragraph("Kept")
    paragraph._p.append(
        parse_xml(
            f'<w:del {nsdecls("w", "m")} w:id="1" w:author="a">'
            f"<m:oMath>{_run('x')}</m:oMath></w:del>"
        )
    )
    paragraph._p.append(_math(f'{_run("+y")}<w:del w:id="2" w:author="a">{_run("z")}</w:del>'))

    assert [e.text for e in _partition(document)] == ["Kept+y"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (f"<m:f>{_arg('num', 'a')}{_arg('den', 'b')}</m:f>", r"\frac{a}{b}"),
        (
            f'<m:f><m:fPr><m:type m:val="noBar"/></m:fPr>{_arg("num", "n")}'
            f"{_arg('den', 'k')}</m:f>",
            r"{n \atop k}",
        ),
        (f"<m:rad><m:deg/>{_arg('e', 'x')}</m:rad>", r"\sqrt{x}"),
        (f"<m:rad>{_arg('deg', '3')}{_arg('e', 'x')}</m:rad>", r"\sqrt[3]{x}"),
        (f"<m:sSub>{_arg('e', 'x')}{_arg('sub', 'i')}</m:sSub>", "x_{i}"),
        (
            f"<m:sSubSup>{_arg('e', 'x')}{_arg('sub', 'i')}{_arg('sup', '2')}</m:sSubSup>",
            "x_{i}^{2}",
        ),
        (f"<m:sSup><m:e>{_SQUARE}</m:e>{_arg('sup', '3')}</m:sSup>", "{r^{2}}^{3}"),
        (
            f"<m:sPre>{_arg('sub', '6')}{_arg('sup', '14')}{_arg('e', 'C')}</m:sPre>",
            "{}_{6}^{14}C",
        ),
        (
            f'<m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr>{_arg("sub", "i=1")}'
            f"{_arg('sup', 'n')}{_arg('e', 'i')}</m:nary>",
            "∑_{i=1}^{n} i",
        ),
        (f"<m:nary><m:sub/><m:sup/>{_arg('e', 'f')}</m:nary>", "∫ f"),
        (
            f"<m:func><m:fName><m:limLow>{_arg('e', 'lim')}{_arg('lim', 'x→0')}</m:limLow>"
            f"</m:fName>{_arg('e', 'x')}</m:func>",
            "lim_{x→0} x",
        ),
        (f"<m:limUpp>{_arg('e', '=')}{_arg('lim', 'def')}</m:limUpp>", "=^{def}"),
        (f"<m:d>{_arg('e', 'a')}{_arg('e', 'b')}</m:d>", "(a|b)"),
        (
            f'<m:d><m:dPr><m:begChr m:val="{{"/><m:endChr m:val=""/></m:dPr>'
            f"<m:e><m:eqArr>{_arg('e', 'a')}{_arg('e', 'b')}</m:eqArr></m:e></m:d>",
            r"\{\begin{aligned}a \\ b\end{aligned}",
        ),
        (f"<m:acc>{_arg('e', 'y')}</m:acc>", "y\u0302"),
        (
            f'<m:bar><m:barPr><m:pos m:val="top"/></m:barPr>{_arg("e", "x")}</m:bar>',
            r"\overline{x}",
        ),
        (
            f"<m:m><m:mr>{_arg('e', 'a')}{_arg('e', 'b')}</m:mr>"
            f"<m:mr>{_arg('e', 'c')}{_arg('e', 'd')}</m:mr></m:m>",
            r"\begin{matrix}a & b \\ c & d\end{matrix}",
        ),
        (f"<m:borderBox>{_arg('e', 'boxed')}</m:borderBox>", "boxed"),
    ],
)
def test_partition_docx_writes_an_equation_as_latex(content: str, expected: str):
    document = docx.Document()
    document.add_paragraph("= ")._p.append(_math(content))

    assert [e.text for e in _partition(document)] == [f"= {expected}"]
