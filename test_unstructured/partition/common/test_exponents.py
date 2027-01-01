"""Test suite for `unstructured.partition.common.exponents` and the partitioners that use it."""

from __future__ import annotations

import io

import docx
import pptx
import pytest
from docx.oxml import OxmlElement
from pptx.util import Inches

from unstructured.documents.elements import Table
from unstructured.partition.common.exponents import exponent_text
from unstructured.partition.docx import partition_docx
from unstructured.partition.html import partition_html
from unstructured.partition.md import partition_md
from unstructured.partition.pptx import partition_pptx


@pytest.mark.parametrize(
    ("base", "superscript", "expected"),
    [
        ("10", "5", "^5"),
        ("limit is 10", "12", "^12"),
        ("5x10", "5", "^5"),
        ("5 \u00d7 10", "5 ", "^5 "),
        ("5\u00d710", "5", "^5"),
        ("(10", "5", "^5"),
        ("10", "-3", "^{-3}"),
        ("10", "\u22123", "^{\u22123}"),
        ("10", "\u20133", "^{\u20133}"),
        ("m s", "-1", "^{-1}"),
        ("(m s)", "-1", "^{-1}"),
    ],
)
def test_exponent_text_recognizes_an_exponent(base: str, superscript: str, expected: str):
    assert exponent_text(base, superscript) == expected


@pytest.mark.parametrize(
    ("base", "superscript"),
    [
        ("1,234", "1"),  # -- footnote marks --
        ("shown before.", "1"),
        ("110", "1"),
        ("2.10", "1"),
        ("1,10", "1"),
        ("CD10", "1"),
        ("10 ", "1"),
        ("10\n", "1"),
        ("10", "1,2"),
        ("10", "*"),
        ("$10", "99"),  # -- cents --
        ("m", "2"),
        ("10", "th"),
        ("", "5"),
        ("", "-3"),
        ("see ", "-3"),
        ("10", ""),
    ],
)
def test_exponent_text_leaves_other_superscripts_alone(base: str, superscript: str):
    assert exponent_text(base, superscript) is None


# -- HTML ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("10<sup>5</sup> CFU/mL", "10^5 CFU/mL"),
        ("10<sup>-3</sup> m<sup>-2</sup> s", "10^{-3} m^{-2} s"),
        ("<b>10<sup>5</sup></b> CFU/mL", "10^5 CFU/mL"),
        ("<span>10</span><sup>5</sup> CFU/mL", "10^5 CFU/mL"),
        ("up to<br/>10<sup>5</sup> CFU/mL", "up to 10^5 CFU/mL"),
        ("10<sup>5</sup> to 10<sup>6</sup>", "10^5 to 10^6"),
        # -- not an exponent --
        ("H<sub>2</sub>O is wet", "H2O is wet"),
        ('see 10<sup><a href="#n1">1</a></sup> here', "see 101 here"),
        ('see 10<sup id="r1">1</sup> here', "see 101 here"),
        ("see 10<br/><sup>1</sup> here", "see 10 1 here"),
        ("noted<sup>1</sup><sup>\u20133</sup> here", "noted1\u20133 here"),
    ],
)
def test_partition_html_keeps_exponents(markup: str, expected: str):
    (element,) = partition_html(text=f"<p>{markup}</p>")
    assert element.text == expected


# -- a number whose parts are in different elements, and what it reads as --
SPLIT_NUMBER_CASES = [
    # -- not a base of 10 --
    ("<span>$</span>10<sup>99</sup>", "$1099"),
    ("<b><i>$</i></b><span>10</span><sup>99</sup>", "$1099"),
    ("$<!-- price -->10<sup>99</sup>", "$1099"),
    ("$<span>10<sup>99</sup></span>", "$1099"),
    ("1<b>10</b><sup>1</sup>", "1101"),
    ("<b>1</b>10<sup>1</sup>", "1101"),
    ("<span>2.</span>10<sup>1</sup>", "2.101"),
    ("2<b>.</b><i>10</i><sup>1</sup>", "2.101"),
    ("<span>1,</span>10<sup>1</sup>", "1,101"),
    # -- a base of 10 --
    ("<b>1</b>0<sup>5</sup>", "10^5"),
    ("5<i>x</i>10<sup>5</sup>", "5x10^5"),
    ("<b>10</b><i><sup>5</sup></i>", "10^5"),
    ("10<!-- power --><sup>5</sup>", "10^5"),
]


@pytest.mark.parametrize(("markup", "expected"), SPLIT_NUMBER_CASES)
def test_partition_html_reads_a_number_across_inline_markup(markup: str, expected: str):
    (paragraph,) = partition_html(text=f"<p>About {markup} here</p>")
    (table,) = partition_html(text=f"<table><tr><td>About {markup} here</td></tr></table>")

    assert paragraph.text == f"About {expected} here"
    assert ("^" in table.text) == ("^" in expected)
    # -- a table cell can have a space before a superscript or between numbers --
    assert table.text.replace(" ", "") == f"About{expected}here"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("costs $<br/>10<sup>5</sup> cells", "costs $ 10^5 cells"),
        ("cells<button>$</button>, 10<sup>5</sup>", "cells, 10^5"),
        ("costs $<button>x</button>10<sup>99</sup>", "costs $1099"),
        ("see 10<button>x</button><sup>1</sup> here", "see 101 here"),
        ('see 10<a href="#n1"><sup>1</sup></a> here', "see 101 here"),
        ('see 10<span id="r1"><sup>1</sup></span> here', "see 101 here"),
        ('costs $<span style="display: none">x </span>10<sup>99</sup>', "costs $x 1099"),
    ],
)
def test_partition_html_respects_breaks_removed_content_and_notes(markup: str, expected: str):
    (paragraph,) = partition_html(text=f"<p>{markup}</p>")
    assert paragraph.text == expected


def test_partition_html_does_not_read_the_text_of_another_cell_or_block():
    table, first, second = partition_html(
        text=(
            "<table><tr><td>$</td><td>10<sup>5</sup></td></tr></table>"
            "<div>costs $<p>10<sup>5</sup> cells</p></div>"
        )
    )
    assert [table.text, first.text, second.text] == ["$ 10^5", "costs $", "10^5 cells"]


def test_partition_html_keeps_exponents_in_a_table():
    (table,) = partition_html(
        text="<table><tr><td>Limit</td><td>10<sup style='vertical-align: super'>5</sup> CFU</td>"
        "<td>9<sup>1</sup></td></tr></table>"
    )

    assert table.text == "Limit 10^5 CFU 9 1"
    assert table.metadata.text_as_html == (
        "<table><tr><td>Limit</td><td>10^5 CFU</td><td>9 1</td></tr></table>"
    )


def test_partition_md_keeps_exponents():
    (element,) = partition_md(text="The limit is 10<sup>5</sup> CFU/mL for this sample.")
    assert element.text == "The limit is 10^5 CFU/mL for this sample."


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("**$**10<sup>99</sup>", "$1099"),
        ("1**10**<sup>1</sup>", "1101"),
        ("*2.*10<sup>1</sup>", "2.101"),
        ("**10**<sup>5</sup>", "10^5"),
    ],
)
def test_partition_md_reads_a_number_across_inline_markup(markup: str, expected: str):
    (element,) = partition_md(text=f"The value is {markup} in this sample.")
    assert element.text == f"The value is {expected} in this sample."


# -- DOCX and PPTX -------------------------------------------------------------------------------

# -- the text of each run, with "^" before that of a superscript run and "_" before a subscript --
RUN_CASES = [
    (["The limit is 10", "^5", " CFU/mL."], "The limit is 10^5 CFU/mL."),
    (["The limit is 1", "0", "^5", " CFU/mL."], "The limit is 10^5 CFU/mL."),
    (["The rate is 10", "^-", "^3", " m", "^-2", "."], "The rate is 10^{-3} m^{-2}."),
    (["An area of 9 m", "^2", " is small."], "An area of 9 m2 is small."),
    (["The total was 1,234", "^1", " here."], "The total was 1,2341 here."),
    (["The value of x10", "_5", " is small."], "The value of x105 is small."),
]


@pytest.mark.parametrize(("runs", "expected"), RUN_CASES)
def test_partition_docx_keeps_exponents(runs: list[str], expected: str):
    document = docx.Document()
    _add_docx_runs(document.add_paragraph(), runs)
    _add_docx_runs(document.add_table(1, 1).cell(0, 0).paragraphs[0], runs)

    paragraph, table = _partition_docx(document)

    assert paragraph.text == expected
    assert isinstance(table, Table)
    assert table.text == expected
    assert table.metadata.text_as_html == f"<table><tr><td>{expected}</td></tr></table>"


def test_partition_docx_reads_a_non_breaking_hyphen_as_the_sign_of_an_exponent():
    document = docx.Document()
    paragraph = document.add_paragraph("The rate is 10")
    run = paragraph.add_run()
    run.font.superscript = True
    run._r.append(OxmlElement("w:noBreakHyphen"))
    run._r.add_t("3")
    paragraph.add_run(" per second.")

    (element,) = _partition_docx(document)

    assert element.text == "The rate is 10^{-3} per second."


@pytest.mark.parametrize(
    ("before", "linked", "after", "expected"),
    [
        ("It costs $", ["10", "^99"], [], "It costs $1099"),
        ("The limit is ", ["10"], ["^5"], "The limit is 10^5"),
        ("The limit is 10", ["^1"], [], "The limit is 101"),
    ],
)
def test_partition_docx_reads_a_number_across_a_link(
    before: str, linked: list[str], after: list[str], expected: str
):
    document = docx.Document()
    paragraph = document.add_paragraph(before)
    _add_docx_runs(paragraph, linked)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.extend([run._r for run in paragraph.runs[1:]])
    paragraph._p.append(hyperlink)
    _add_docx_runs(paragraph, after)

    (element,) = _partition_docx(document)

    assert element.text == expected


@pytest.mark.parametrize(("runs", "expected"), RUN_CASES)
def test_partition_pptx_keeps_exponents(runs: list[str], expected: str):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    box = slide.shapes.add_textbox(0, 0, Inches(5), Inches(1))
    _add_pptx_runs(box.text_frame.paragraphs[0], runs)
    grid = slide.shapes.add_table(1, 1, 0, Inches(2), Inches(5), Inches(1)).table
    _add_pptx_runs(grid.cell(0, 0).text_frame.paragraphs[0], runs)
    _add_pptx_runs(slide.notes_slide.notes_text_frame.paragraphs[0], runs)
    file = io.BytesIO()
    presentation.save(file)
    file.seek(0)

    notes, paragraph, table = partition_pptx(file=file, include_slide_notes=True)

    assert notes.text == expected
    assert paragraph.text == expected
    assert table.text == expected
    assert table.metadata.text_as_html == f"<table><tr><td>{expected}</td></tr></table>"


def _add_docx_runs(paragraph, runs: list[str]) -> None:
    for text in runs:
        run = paragraph.add_run(text.lstrip("^_"))
        if text[0] == "^":
            run.font.superscript = True
        elif text[0] == "_":
            run.font.subscript = True


def _add_pptx_runs(paragraph, runs: list[str]) -> None:
    for text in runs:
        run = paragraph.add_run()
        run.text = text.lstrip("^_")
        if text[0] in "^_":
            run.font._element.set("baseline", "30000" if text[0] == "^" else "-25000")


def _partition_docx(document):
    file = io.BytesIO()
    document.save(file)
    file.seek(0)
    return partition_docx(file=file)
