"""Read the links that Word stores as `HYPERLINK` fields rather than as `w:hyperlink` elements."""

from __future__ import annotations

import io
from typing import Iterator

import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.text.paragraph import Paragraph

from unstructured.documents.elements import Element, Image
from unstructured.partition.docx import (
    DocxPartitionerOptions,
    _parse_hyperlink_instruction,
    partition_docx,
)


def _run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def _mark(kind: str) -> str:
    return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'


def _instruction(text: str) -> str:
    return f'<w:r><w:instrText xml:space="preserve">{text}</w:instrText></w:r>'


def _field(instruction: str, result: str) -> str:
    """A field the way Word writes it, as a series of runs."""
    return f"{_mark('begin')}{_instruction(instruction)}{_mark('separate')}{result}{_mark('end')}"


def _partition(*paragraphs: str) -> list[Element]:
    document = docx.Document()
    for inner_xml in paragraphs:
        document.add_paragraph()._p.getparent().insert(
            -1, parse_xml(f"<w:p {nsdecls('w')}>{inner_xml}</w:p>")
        )
    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    return partition_docx(file=stream, languages=["eng"])


@pytest.mark.parametrize(
    "link",
    [
        _field(' HYPERLINK "https://example.com/a?b=1&amp;c=2" ', _run("our site")),
        # -- Word can split the instruction and the text into several runs --
        _mark("begin")
        + _instruction(' HYPERLINK "https://example.com/')
        + _instruction('a?b=1&amp;c=2" ')
        + _mark("separate")
        + _run("our ")
        + _run("site")
        + _mark("end"),
        "<w:fldSimple w:instr=' HYPERLINK \"https://example.com/a?b=1&amp;c=2\" '>"
        + _run("our site")
        + "</w:fldSimple>",
        # -- inserted with track changes on --
        '<w:ins w:id="1" w:author="a">'
        + _field(' HYPERLINK "https://example.com/a?b=1&amp;c=2" ', _run("our site"))
        + "</w:ins>",
    ],
)
def test_partition_docx_reads_the_url_of_a_hyperlink_field(link: str):
    (element,) = _partition(_run("See ") + link + _run(" for details."))

    assert element.text == "See our site for details."
    assert element.metadata.link_texts == ["our site"]
    assert element.metadata.link_urls == ["https://example.com/a?b=1&c=2"]
    assert element.metadata.links == [
        {"text": "our site", "url": "https://example.com/a?b=1&c=2", "start_index": 4}
    ]


def test_partition_docx_reads_several_hyperlink_fields_in_one_paragraph():
    (element,) = _partition(
        _field('HYPERLINK "https://a.com"', _run("One"))
        + _run(" and ")
        + _field('HYPERLINK "https://b.com"', _run("two"))
        + _run(".")
    )

    assert element.text == "One and two."
    assert element.metadata.link_urls == ["https://a.com", "https://b.com"]


@pytest.mark.parametrize(
    "field",
    [
        # -- a jump within the document has no address, as in a table of contents --
        _field(' HYPERLINK \\l "_Toc1" ', _run("the text")),
        _field(" REF _Ref1 \\h ", _run("the text")),
        # -- a field that does not end in this paragraph --
        _mark("begin")
        + _instruction('HYPERLINK "https://a.com"')
        + _mark("separate")
        + _run("the text"),
        # -- another field inside the link --
        _field('HYPERLINK "https://a.com"', _run("the ") + _field("REF x", _run("text"))),
        # -- a link that already is a regular hyperlink --
        '<w:hyperlink w:anchor="part-2">'
        + "<w:fldSimple w:instr='HYPERLINK \"https://a.com\"'>"
        + _run("the text")
        + "</w:fldSimple></w:hyperlink>",
        # -- a link that was deleted with track changes on --
        '<w:del w:id="1" w:author="a">'
        + _field('HYPERLINK "https://a.com"', "<w:r><w:delText>gone</w:delText></w:r>")
        + "</w:del>"
        + _run("the text"),
    ],
)
def test_partition_docx_keeps_the_text_of_other_fields(field: str):
    (element,) = _partition(_run("See ") + field)

    assert element.text == "See the text"
    assert element.metadata.link_urls is None


def test_partition_docx_keeps_the_page_of_text_around_a_page_break_in_a_hyperlink_field():
    elements = _partition(
        _run("Before ")
        + _field(
            'HYPERLINK "https://a.com"',
            _run("one") + "<w:r><w:lastRenderedPageBreak/><w:t>two</w:t></w:r>",
        )
        + _run(" after")
    )

    assert [(e.text, e.metadata.page_number) for e in elements if e.text] == [
        ("Before one", 1),
        ("two after", 2),
    ]


def test_partition_docx_keeps_the_text_of_a_hyperlink_field_before_a_page_break():
    elements = _partition(
        "<w:fldSimple w:instr='HYPERLINK \"https://a.com\"'>"
        + _run("Our site")
        + "</w:fldSimple><w:r><w:lastRenderedPageBreak/><w:t>has details.</w:t></w:r>"
    )

    assert [(e.text, e.metadata.page_number) for e in elements if e.text] == [
        ("Our site", 1),
        ("has details.", 2),
    ]


@pytest.mark.parametrize(
    "field",
    [
        _field('HYPERLINK "https://a.com"', "{picture}"),
        "<w:fldSimple w:instr='HYPERLINK \"https://a.com\"'>{picture}</w:fldSimple>",
    ],
)
@pytest.mark.parametrize("picture", ["<w:drawing/>", "<w:pict/>"])
def test_partition_docx_shows_a_picture_in_a_hyperlink_field_to_the_picture_partitioner(
    monkeypatch: pytest.MonkeyPatch, field: str, picture: str
):
    class FakePicturePartitioner:
        @classmethod
        def iter_elements(
            cls, paragraph: Paragraph, opts: DocxPartitionerOptions
        ) -> Iterator[Image]:
            for run in paragraph.runs:
                if run._r.xpath("w:drawing | w:pict"):
                    yield Image("A picture")

    monkeypatch.setattr(DocxPartitionerOptions, "_PicturePartitionerCls", FakePicturePartitioner)

    elements = _partition(
        _run("See ") + field.replace("{picture}", f"<w:r>{picture}</w:r>") + _run("this.")
    )

    assert [e.text for e in elements] == ["See this.", "A picture"]


@pytest.mark.parametrize(
    ("instruction", "expected_value"),
    [
        (' HYPERLINK "https://a.com" ', ("https://a.com", "")),
        ("hyperlink https://a.com", ("https://a.com", "")),
        (
            'HYPERLINK "https://a.com" \\l "part-2" \\o "A \\"tip\\"" \\h',
            ("https://a.com", "part-2"),
        ),
        ('HYPERLINK \\t "_blank" "https://a.com"', ("https://a.com", "")),
        (r'HYPERLINK "file:///C:\\docs\\a b.docx"', (r"file:///C:\docs\a b.docx", "")),
        ('HYPERLINK "https://a.com', ("https://a.com", "")),
        (r'HYPERLINK \* MERGEFORMAT "https://a.com"', ("https://a.com", "")),
        (r'HYPERLINK "https://a.com" \l "part-2" \* MERGEFORMAT', ("https://a.com", "part-2")),
        (r'HYPERLINK \# "0.00" \@ "d MMMM yyyy" "https://a.com"', ("https://a.com", "")),
        (' HYPERLINK \\l "_Toc1" ', None),
        (r'HYPERLINK \l "_Toc1" \* MERGEFORMAT', None),
        ("HYPERLINK", None),
        ("PAGEREF _Toc1 \\h", None),
        ("", None),
    ],
)
def test_parse_hyperlink_instruction(instruction: str, expected_value: tuple[str, str] | None):
    assert _parse_hyperlink_instruction(instruction) == expected_value
