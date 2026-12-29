"""Equations in PPTX paragraphs, which python-pptx does not read."""

from __future__ import annotations

import io

import pptx
import pytest
from pptx.oxml import parse_xml
from pptx.util import Inches

from unstructured.documents.elements import ListItem, NarrativeText, Text, Title
from unstructured.partition.pptx import partition_pptx

_NAMESPACES = (
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
)


def _run(text: str) -> str:
    properties = '<a:rPr lang="en-US" i="1"><a:latin typeface="Cambria Math"/></a:rPr>'
    return f"<m:r>{properties}<m:t>{text}</m:t></m:r>"


def _fraction(numerator: str, denominator: str) -> str:
    return f"<m:f><m:num>{_run(numerator)}</m:num><m:den>{_run(denominator)}</m:den></m:f>"


def _inline(content: str):
    return parse_xml(f"<a14:m {_NAMESPACES}><m:oMath>{content}</m:oMath></a14:m>")


def _display(*contents: str):
    equations = "".join(f"<m:oMath>{content}</m:oMath>" for content in contents)
    return parse_xml(f"<a14:m {_NAMESPACES}><m:oMathPara>{equations}</m:oMathPara></a14:m>")


def _wrap(shape) -> None:
    """Wrap `shape` the way PowerPoint does when its text has an equation."""
    wrapper = parse_xml(
        f'<mc:AlternateContent {_NAMESPACES}><mc:Choice Requires="a14"/><mc:Fallback/>'
        "</mc:AlternateContent>"
    )
    shape._element.addprevious(wrapper)
    wrapper[0].append(shape._element)


@pytest.fixture
def presentation():
    presentation = pptx.Presentation()
    presentation.slides.add_slide(presentation.slide_layouts[5])
    return presentation


def _add_text_box(presentation, text: str = ""):
    text_box = presentation.slides[0].shapes.add_textbox(0, Inches(3), Inches(5), Inches(1))
    text_box.text_frame.text = text
    return text_box


def _partition(presentation, **kwargs):
    file = io.BytesIO()
    presentation.save(file)
    file.seek(0)
    return partition_pptx(file=file, **kwargs)


def test_partition_pptx_keeps_an_inline_equation_in_its_sentence(presentation):
    text_box = _add_text_box(presentation, "The mean speed is ")
    paragraph = text_box.text_frame.paragraphs[0]
    paragraph._p.append(_inline(_run("v=") + _fraction("d", "t")))
    paragraph.add_run().text = " where d is the distance."
    _wrap(text_box)

    elements = _partition(presentation)

    assert elements == [NarrativeText(r"The mean speed is v=\frac{d}{t} where d is the distance.")]
    assert elements[0].metadata.emphasized_text_contents is None


def test_partition_pptx_emits_a_text_box_that_holds_only_an_equation(presentation):
    text_box = _add_text_box(presentation)
    text_box.text_frame.paragraphs[0]._p.append(_display(_run("a=b"), _run("c=d")))
    _wrap(text_box)

    assert _partition(presentation) == [Text("a=b\nc=d")]


def test_partition_pptx_keeps_the_type_of_a_bullet_and_a_title_that_are_equations(presentation):
    title = presentation.slides[0].shapes.title
    title.text_frame.paragraphs[0]._p.append(_inline(_run("a=b")))
    bullet = _add_text_box(presentation).text_frame.paragraphs[0]._p
    bullet.append(parse_xml(f'<a:pPr {_NAMESPACES}><a:buChar char="•"/></a:pPr>'))
    bullet.append(_inline(_run("c=d")))

    assert _partition(presentation) == [Title("a=b"), ListItem("c=d")]


def test_partition_pptx_keeps_an_equation_in_a_table_cell(presentation):
    shape = presentation.slides[0].shapes.add_table(1, 2, 0, 0, Inches(5), Inches(1))
    shape.table.cell(0, 0).text = "Speed"
    paragraph = shape.table.cell(0, 1).text_frame.paragraphs[0]
    paragraph._p.append(_inline(_fraction("d", "t")))
    link = paragraph.add_run()
    link.text = "source"
    link.hyperlink.address = "https://example.com"
    _wrap(shape)

    (table,) = _partition(presentation)

    assert table.text == r"Speed \frac{d}{t}source"
    assert table.metadata.text_as_html == (
        r"<table><tr><td>Speed</td><td>\frac{d}{t}source</td></tr></table>"
    )
    assert table.metadata.link_start_indexes == [table.text.index("source")]


def test_partition_pptx_keeps_the_slide_notes_when_they_have_an_equation(presentation):
    notes_slide = presentation.slides[0].notes_slide
    notes_slide.notes_text_frame.text = "Explain that "
    notes_slide.notes_text_frame.paragraphs[0]._p.append(_inline(_run("a=b")))
    _wrap(notes_slide.notes_placeholder)

    assert _partition(presentation, include_slide_notes=True) == [NarrativeText("Explain that a=b")]


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("𝑎𝑧𝐴𝑍ℎ", "azAZh"),
        ("𝛼𝜔𝛤𝜕𝛻", "αωΓ∂∇"),
        # -- variants of a letter stay apart --
        ("𝜀𝜖𝜑𝜙", "εϵφϕ"),
        # -- bold, script and double-struck letters stay --
        ("𝐱𝒙𝓛ℝ", "𝐱𝒙𝓛ℝ"),
    ],
)
def test_partition_pptx_writes_an_italic_letter_as_a_plain_one(
    presentation, stored: str, expected: str
):
    paragraph = _add_text_box(presentation).text_frame.paragraphs[0]
    paragraph._p.append(_inline(_run(stored)))

    assert [e.text for e in _partition(presentation)] == [expected]


def test_partition_pptx_leaves_out_the_prompt_of_an_empty_equation(presentation):
    # -- an empty equation as PowerPoint 16 saves it --
    empty_equation = parse_xml(
        f"<a:p {_NAMESPACES}><a:pPr/><a14:m><m:oMathPara>"
        '<m:oMathParaPr><m:jc m:val="centerGroup"/></m:oMathParaPr><m:oMath>'
        '<a:fld id="{45E4C9AA-8DE8-44AF-98E1-A9C14E0804D9}" type="mathplaceholder">'
        '<a:rPr lang="en-US" sz="2400" i="1"><a:latin typeface="Cambria Math" '
        'panose="02040503050406030204" pitchFamily="18" charset="0"/></a:rPr>'
        "<a:t>Type equation here.</a:t></a:fld>"
        '</m:oMath></m:oMathPara></a14:m><a:endParaRPr lang="en-US" sz="2400" dirty="0"/></a:p>'
    )
    text_box = _add_text_box(presentation, "The speed is measured in metres per second.")
    text_box.text_frame.paragraphs[0]._p.addprevious(empty_equation)
    _wrap(text_box)

    assert _partition(presentation) == [
        NarrativeText("The speed is measured in metres per second.")
    ]
