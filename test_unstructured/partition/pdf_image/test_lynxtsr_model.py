"""The real `lynxtsr` package and its released model files, on a table drawn here.

The drawing gives the right answer: the ruling lines are the edges of the cells, and every word is
put into a known cell.

Runs only with `make test-lynxtsr-model`: it needs the `lynxtsr` extra and the model files (48 MB),
which come from Hugging Face the first time, and the unit suite must not depend on that download.
"""

from __future__ import annotations

import os

import pytest
from PIL import Image, ImageDraw, ImageFont
from unstructured_inference.models import tables

from unstructured.partition.pdf_image import ocr

if os.environ.get("TEST_LYNXTSR_MODEL") != "true":
    pytest.skip("runs with `make test-lynxtsr-model`", allow_module_level=True)

# | Part   | 2025         |
# |        | Units | Cost |
# | Filter | 310   |      |
# | Belt   | 64    | 9.50 |
_COLUMN_LINES = [10, 210, 410, 610]
_ROW_LINES = [10, 50, 90, 130, 170]
_CELLS = [  # row, column, row span, column span, text, where the text is written
    (0, 0, 2, 1, "Part", (20, 40)),
    (0, 1, 1, 2, "2025", (380, 20)),
    (1, 1, 1, 1, "Units", (220, 60)),
    (1, 2, 1, 1, "Cost", (420, 60)),
    (2, 0, 1, 1, "Filter", (20, 100)),
    (2, 1, 1, 1, "310", (220, 100)),
    (2, 2, 1, 1, "", None),
    (3, 0, 1, 1, "Belt", (20, 140)),
    (3, 1, 1, 1, "64", (220, 140)),
    (3, 2, 1, 1, "9.50", (420, 140)),
]


def _drawn_box(row, column, row_span, column_span):
    return (
        _COLUMN_LINES[column],
        _ROW_LINES[row],
        _COLUMN_LINES[column + column_span],
        _ROW_LINES[row + row_span],
    )


def _draw_table():
    """The picture of the table, and its words as the OCR agent would give them."""
    image = Image.new("RGB", (620, 180), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(18)
    tokens = []
    for row, column, row_span, column_span, text, position in _CELLS:
        draw.rectangle(_drawn_box(row, column, row_span, column_span), outline="black", width=2)
        if text:
            draw.text(position, text, fill="black", font=font)
            bbox = [float(edge) for edge in draw.textbbox(position, text, font=font)]
            number = {"span_num": len(tokens), "line_num": 0, "block_num": 0}
            tokens.append({"bbox": bbox, "text": text, **number})
    return image, tokens


def test_lynxtsr_finds_the_text_and_the_place_of_every_cell(monkeypatch):
    monkeypatch.setenv("TABLE_STRUCTURE_MODEL", "lynxtsr")
    image, tokens = _draw_table()

    cells = ocr.load_tables_agent().predict(image, ocr_tokens=tokens, result_format="cells")

    assert [
        (c["row_nums"][0], c["column_nums"][0], len(c["row_nums"]), len(c["column_nums"]))
        for c in cells
    ] == [cell[:4] for cell in _CELLS]
    assert [c["cell text"] for c in cells] == [cell[4] for cell in _CELLS]
    for cell, (row, column, row_span, column_span, *_) in zip(cells, _CELLS):
        # the outer edges of the grid are those of the picture, 10 pixels outside the outer lines
        assert cell["bbox"] == pytest.approx(_drawn_box(row, column, row_span, column_span), abs=11)
    inner_columns = {c["bbox"][0] for c in cells if c["column_nums"][0] > 0}
    inner_rows = {c["bbox"][1] for c in cells if c["row_nums"][0] > 0}
    assert sorted(inner_columns) == pytest.approx(_COLUMN_LINES[1:-1], abs=4)
    assert sorted(inner_rows) == pytest.approx(_ROW_LINES[1:-1], abs=4)
    assert tables.cells_to_html(cells) == (
        '<table><thead><tr><th rowspan="2">Part</th><th colspan="2">2025</th></tr>'
        "<tr><th>Units</th><th>Cost</th></tr></thead>"
        "<tbody><tr><td>Filter</td><td>310</td><td></td></tr>"
        "<tr><td>Belt</td><td>64</td><td>9.50</td></tr></tbody></table>"
    )
