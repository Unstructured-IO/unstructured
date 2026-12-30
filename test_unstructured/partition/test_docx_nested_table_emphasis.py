"""Preserve emphasis inside nested Word tables."""

import io

import docx
import pytest

from unstructured.partition.docx import partition_docx


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_nested_table_emphasis_matches_extracted_text_order(infer_table_structure: bool):
    document = docx.Document()
    outer = document.add_table(rows=1, cols=1)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].add_run("Before").bold = True
    nested = cell.add_table(rows=2, cols=2)
    merged = nested.cell(0, 0).merge(nested.cell(1, 0))
    merged.paragraphs[0].add_run("Merged").italic = True
    nested.cell(0, 1).paragraphs[0].add_run("First").bold = True
    deepest = nested.cell(1, 1).add_table(rows=1, cols=1)
    run = deepest.cell(0, 0).paragraphs[0].add_run("Deep")
    run.bold = True
    run.italic = True
    cell.paragraphs[-1].add_run("After").bold = True

    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    (table,) = partition_docx(
        file=stream,
        languages=["eng"],
        infer_table_structure=infer_table_structure,
    )

    assert table.text == "Before Merged First Deep After"
    assert table.metadata.emphasized_text_contents == [
        "Before",
        "Merged",
        "First",
        "Deep",
        "Deep",
        "After",
    ]
    assert table.metadata.emphasized_text_tags == ["b", "i", "b", "b", "i", "b"]
