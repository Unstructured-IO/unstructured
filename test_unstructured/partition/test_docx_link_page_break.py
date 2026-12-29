"""Keep the text of a link that stands next to a rendered page break."""

from __future__ import annotations

import io

import docx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from unstructured.documents.elements import Element, PageBreak
from unstructured.partition.docx import partition_docx

_BREAK = "<w:lastRenderedPageBreak/>"
_URL = "https://example.com"


def _run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def _link(text: str) -> str:
    return f'<w:hyperlink r:id="rIdLink">{_run(text)}</w:hyperlink>'


def _partition(*paragraphs: str) -> list[Element]:
    document = docx.Document()
    document.part.rels.add_relationship(RT.HYPERLINK, _URL, "rIdLink", is_external=True)
    for inner_xml in paragraphs:
        document.element.body.insert(-1, parse_xml(f"<w:p {nsdecls('w', 'r')}>{inner_xml}</w:p>"))
    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    return partition_docx(file=stream, languages=["eng"])


@pytest.mark.parametrize(
    ("paragraph", "expected_value"),
    [
        # -- the link is all there is before the break --
        (
            _link("Our site") + f"<w:r>{_BREAK}<w:t>has the details.</w:t></w:r>",
            [("Our site", 1, [_URL]), ("has the details.", 2, None)],
        ),
        (
            _link("Our site") + f"<w:r>{_BREAK}</w:r>" + _run("has the details."),
            [("Our site", 1, [_URL]), ("has the details.", 2, None)],
        ),
        # -- the link is all there is after the break --
        (
            _run("The details are on") + f"<w:r>{_BREAK}</w:r>" + _link("our site"),
            [("The details are on", 1, None), ("our site", 2, [_URL])],
        ),
        # -- the link is all there is in the paragraph --
        (f"<w:r>{_BREAK}</w:r>" + _link("Our site"), [("Our site", 2, [_URL])]),
        (_link("Our site") + f"<w:r>{_BREAK}</w:r>", [("Our site", 1, [_URL])]),
        # -- a link on each page --
        (
            _link("Our site") + f"<w:r>{_BREAK}</w:r>" + _link("your site"),
            [("Our site", 1, [_URL]), ("your site", 2, [_URL])],
        ),
    ],
)
def test_partition_docx_keeps_a_link_next_to_a_page_break(
    paragraph: str, expected_value: list[tuple[str, int, list[str] | None]]
):
    elements = [e for e in _partition(paragraph) if not isinstance(e, PageBreak)]

    assert [
        (e.text, e.metadata.page_number, e.metadata.link_urls) for e in elements
    ] == expected_value


def test_partition_docx_does_not_add_an_element_for_a_break_with_no_link_beside_it():
    elements = _partition(_run("One"), f"<w:r>{_BREAK}</w:r>" + _run("two"))

    assert [(type(e).__name__, e.text) for e in elements] == [
        ("Text", "One"),
        ("PageBreak", ""),
        ("Text", "two"),
    ]
