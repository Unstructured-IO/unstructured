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


def _nary(properties: str) -> str:
    limits = _arg("sub", "a") + _arg("sup", "b")
    return f"<m:nary><m:naryPr>{properties}</m:naryPr>{limits}{_arg('e', 'x')}</m:nary>"


def _math(content: str, tag: str = "oMath"):
    return parse_xml(f"<m:{tag} {nsdecls('m', 'w')}>{content}</m:{tag}>")


def _partition(document):
    file = io.BytesIO()
    document.save(file)
    file.seek(0)
    return partition_docx(file=file)


_UNDERBRACE = f"<m:limLow>{_arg('e', 'a+b')}{_arg('lim', '⏟')}</m:limLow>"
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
    "structure",
    [
        "<m:f>{pr}<m:num>{x}</m:num><m:den>{x}</m:den></m:f>",
        "<m:rad>{pr}<m:deg/><m:e>{x}</m:e></m:rad>",
        "<m:d>{pr}<m:e>{x}</m:e></m:d>",
        "<m:nary>{pr}<m:sub/><m:sup/><m:e>{x}</m:e></m:nary>",
    ],
)
def test_partition_docx_leaves_out_a_deleted_structure(structure: str):
    tag = structure[3 : structure.index(">")]
    deletion = '<w:del w:id="1" w:author="a"'
    content = structure.format(
        pr=f"<m:{tag}Pr><m:ctrlPr>{deletion}/></m:ctrlPr></m:{tag}Pr>",
        x=f"{deletion}>{_run('x')}</w:del>",
    )
    document = docx.Document()
    document.add_paragraph("Kept")._p.append(_math(content + _run("+y")))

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
        (f"<m:rad>{_arg('deg', '[n]')}{_arg('e', 'x')}</m:rad>", r"\sqrt[{[n]}]{x}"),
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
        (_nary("<m:subHide/>"), "∫^{b} x"),
        (_nary('<m:subHide m:val="1"/><m:supHide m:val="0"/>'), "∫^{b} x"),
        (_nary('<m:subHide m:val="off"/><m:supHide m:val="on"/>'), "∫_{a} x"),
        (_nary('<m:subHide m:val="1"/><m:supHide m:val="1"/>'), "∫ x"),
        (_nary('<m:subHide m:val="0"/><m:supHide m:val="0"/>'), "∫_{a}^{b} x"),
        (_nary('<m:subHide m:val="false"/><m:supHide m:val="true"/>'), "∫_{a} x"),
        (_nary("<m:supHide/>"), "∫_{a} x"),
        (
            f"<m:func><m:fName><m:limLow>{_arg('e', 'lim')}{_arg('lim', 'x→0')}</m:limLow>"
            f"</m:fName>{_arg('e', 'x')}</m:func>",
            r"\lim_{x→0} x",
        ),
        (f"<m:limUpp>{_arg('e', '=')}{_arg('lim', 'def')}</m:limUpp>", r"\overset{def}{=}"),
        (f"<m:d>{_arg('e', 'a')}{_arg('e', 'b')}</m:d>", "(a|b)"),
        (
            f'<m:d><m:dPr><m:begChr m:val="{{"/><m:endChr m:val=""/></m:dPr>'
            f"<m:e><m:eqArr>{_arg('e', 'a')}{_arg('e', 'b')}</m:eqArr></m:e></m:d>",
            r"\{\begin{aligned}a \\ b\end{aligned}",
        ),
        (f"<m:func>{_arg('fName', 'sin')}{_arg('e', 'x')}</m:func>", r"\sin x"),
        (f"<m:func>{_arg('fName', 'erf')}{_arg('e', 'x')}</m:func>", "erf x"),
        (
            f"<m:limLow><m:e><m:sSub>{_arg('e', 'x')}{_arg('sub', '1')}</m:sSub></m:e>"
            f"{_arg('lim', 'k')}</m:limLow>",
            r"\underset{k}{x_{1}}",
        ),
        (
            f"<m:limLow>{_arg('e', 'a+b')}{_arg('lim', 'k')}</m:limLow>",
            r"\underset{k}{a+b}",
        ),
        (f"<m:limLow>{_arg('e', 'a+b')}<m:lim/></m:limLow>", "a+b"),
        # -- pandoc writes `\underbrace` as a limit, without `m:groupChr` --
        (_UNDERBRACE, r"\underbrace{a+b}"),
        (
            f"<m:limLow><m:e>{_UNDERBRACE}</m:e>{_arg('lim', 'n')}</m:limLow>",
            r"\underbrace{a+b}_{n}",
        ),
        (
            f"<m:limLow><m:e>{_UNDERBRACE}{_run('+c')}</m:e>{_arg('lim', 'n')}</m:limLow>",
            r"\underset{n}{\underbrace{a+b}+c}",
        ),
        (
            f"<m:limLow><m:e><m:limLow><m:e>{_UNDERBRACE}</m:e>{_arg('lim', 'n')}</m:limLow>"
            f"</m:e>{_arg('lim', 'k')}</m:limLow>",
            r"\underset{k}{\underbrace{a+b}_{n}}",
        ),
        (f"<m:limUpp>{_arg('e', 'a+b')}{_arg('lim', '⏞')}</m:limUpp>", r"\overbrace{a+b}"),
        (f"<m:sSub><m:e/>{_arg('sub', 'i')}</m:sSub>", "{}_{i}"),
        (f"<m:acc>{_arg('e', 'y')}</m:acc>", r"\hat{y}"),
        (
            f'<m:acc><m:accPr><m:chr m:val="\u20d7"/></m:accPr>{_arg("e", "AB")}</m:acc>',
            r"\vec{AB}",
        ),
        (
            f"<m:acc><m:e><m:f>{_arg('num', 'a')}{_arg('den', 'b')}</m:f></m:e></m:acc>",
            r"\hat{\frac{a}{b}}",
        ),
        (f"<m:groupChr>{_arg('e', 'a+b')}</m:groupChr>", r"\underbrace{a+b}"),
        (
            f"<m:limLow><m:e><m:groupChr><m:e>{_SQUARE}</m:e></m:groupChr></m:e>"
            f"{_arg('lim', 'n')}</m:limLow>",
            r"\underbrace{r^{2}}_{n}",
        ),
        (
            f'<m:groupChr><m:groupChrPr><m:chr m:val="→"/></m:groupChrPr>{_arg("e", "Δ")}'
            "</m:groupChr>",
            r"\underrightarrow{Δ}",
        ),
        (
            f'<m:groupChr><m:groupChrPr><m:chr m:val="⇒"/><m:pos m:val="top"/></m:groupChrPr>'
            f"{_arg('e', 'x')}</m:groupChr>",
            r"\overset{⇒}{x}",
        ),
        (f'<m:phant><m:phantPr><m:show m:val="0"/></m:phantPr>{_arg("e", "x")}</m:phant>', ""),
        (f"<m:phant>{_arg('e', 'x')}</m:phant>", "x"),
        ("<m:r><m:t>a=b</m:t><w:br/><m:t>c=d</m:t></m:r>", "a=b\nc=d"),
        (_run(r"50% #1 a&amp;b x_1 {y} \n"), r"50\% \#1 a\&b x\_1 \{y\} \backslash n"),
        (
            f"<m:eqArr>{_arg('e', 'a&amp;=b')}{_arg('e', 'c&amp;=d')}</m:eqArr>",
            r"\begin{aligned}a&=b \\ c&=d\end{aligned}",
        ),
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


@pytest.mark.parametrize(
    ("char", "command"),
    [
        ("^", "hat"),
        ("~", "tilde"),
        ("´", "acute"),
        ("`", "grave"),
        ("˙", "dot"),
        ("¨", "ddot"),
        ("ˇ", "check"),
        ("˘", "breve"),
        ("‾", "bar"),
        ("\u20ef", "underrightarrow"),
        ("#", r"overset{\#}"),
    ],
)
def test_partition_docx_reads_an_accent_character(char: str, command: str):
    accent = f'<m:acc><m:accPr><m:chr m:val="{char}"/></m:accPr>{_arg("e", "x")}</m:acc>'
    document = docx.Document()
    document.add_paragraph()._p.append(_math(accent))

    assert [e.text for e in _partition(document)] == [f"\\{command}{{x}}"]


@pytest.mark.parametrize(
    ("hide_degree", "expected"),
    [
        ("<m:degHide/>", r"\sqrt{x}"),
        ('<m:degHide m:val="1"/>', r"\sqrt{x}"),
        ('<m:degHide m:val="0"/>', r"\sqrt[3]{x}"),
        ("", r"\sqrt[3]{x}"),
    ],
)
def test_partition_docx_respects_hidden_radical_degree(hide_degree: str, expected: str):
    document = docx.Document()
    radical = f"<m:rad><m:radPr>{hide_degree}</m:radPr>{_arg('deg', '3')}{_arg('e', 'x')}</m:rad>"
    document.add_paragraph()._p.append(_math(radical))

    assert [e.text for e in _partition(document)] == [expected]
