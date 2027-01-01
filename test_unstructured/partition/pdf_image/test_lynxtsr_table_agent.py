"""Tests for the optional LynxTSR table structure model.

A small stand-in replaces the `lynxtsr` package, so these tests need neither the package nor its
model files. `test_lynxtsr_model.py` runs the real ones.
"""

from __future__ import annotations

import sys
import threading
import time
import types
from dataclasses import dataclass, field
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image
from unstructured_inference.inference.elements import TextRegions
from unstructured_inference.inference.layout import PageLayout
from unstructured_inference.inference.layoutelement import LayoutElements
from unstructured_inference.models import tables

from unstructured.chunking.basic import chunk_elements
from unstructured.documents.elements import ElementMetadata, ElementType, Table
from unstructured.partition.pdf_image import lynxtsr_table_agent, ocr
from unstructured.partition.pdf_image.lynxtsr_table_agent import (
    LynxTSRTableAgent,
    _count_header_rows,
    get_lynxtsr_table_agent,
)
from unstructured.utils import dependency_exists


@dataclass
class _Cell:
    row: int
    col: int
    row_span: int
    col_span: int
    box: tuple[float, float, float, float]


@dataclass
class _Table:
    cells: list[_Cell] = field(default_factory=list)


# | Part   | 2025         |
# |        | Units | Cost |
# | Filter | 310   |      |
# | Belt   | 64    |      |
_TABLE = _Table(
    [
        _Cell(0, 0, 2, 1, (0, 0, 100, 40)),
        _Cell(0, 1, 1, 2, (100, 0, 300, 20)),
        _Cell(1, 1, 1, 1, (100, 20, 200, 40)),
        _Cell(1, 2, 1, 1, (200, 20, 300, 40)),
        _Cell(2, 0, 1, 1, (0, 40, 100, 60)),
        _Cell(2, 1, 1, 1, (100, 40, 200, 60)),
        _Cell(2, 2, 1, 1, (200, 40, 300, 60)),
        _Cell(3, 0, 1, 1, (0, 60, 100, 80)),
        _Cell(3, 1, 1, 1, (100, 60, 200, 80)),
        _Cell(3, 2, 1, 1, (200, 60, 300, 80)),
    ]
)
_WORDS = [
    ("Part", (10, 12, 40, 28)),
    ("2025", (180, 4, 220, 16)),
    ("Units", (120, 24, 160, 36)),
    ("Cost", (220, 24, 260, 36)),
    ("Filter", (10, 44, 50, 56)),
    ("310", (120, 44, 150, 56)),
    ("Belt", (10, 64, 40, 76)),
    ("64", (120, 64, 140, 76)),
]
_HTML = (
    '<table><thead><tr><th rowspan="2">Part</th><th colspan="2">2025</th></tr>'
    "<tr><th>Units</th><th>Cost</th></tr></thead>"
    "<tbody><tr><td>Filter</td><td>310</td><td></td></tr>"
    "<tr><td>Belt</td><td>64</td><td></td></tr></tbody></table>"
)


def _tokens(words=_WORDS):
    return [
        {"bbox": list(box), "text": text, "span_num": i, "line_num": 0, "block_num": 0}
        for i, (text, box) in enumerate(words)
    ]


@pytest.fixture
def fake_lynxtsr(monkeypatch):
    """Install a stand-in `lynxtsr` whose reader returns `_TABLE`."""
    reader = MagicMock()
    reader.read.return_value = _TABLE
    module = types.ModuleType("lynxtsr")
    module.TableReader = MagicMock(return_value=reader)
    monkeypatch.setitem(sys.modules, "lynxtsr", module)
    monkeypatch.setattr(lynxtsr_table_agent, "_agent", None)
    dependency_exists.cache_clear()
    yield module
    dependency_exists.cache_clear()


def test_predict_returns_cells_that_the_html_step_accepts(fake_lynxtsr):
    cells = LynxTSRTableAgent().predict(Image.new("RGB", (300, 80)), ocr_tokens=_tokens())

    assert [(c["row_nums"], c["column_nums"], c["cell text"]) for c in cells] == [
        ([0, 1], [0], "Part"),
        ([0], [1, 2], "2025"),
        ([1], [1], "Units"),
        ([1], [2], "Cost"),
        ([2], [0], "Filter"),
        ([2], [1], "310"),
        ([2], [2], ""),
        ([3], [0], "Belt"),
        ([3], [1], "64"),
        ([3], [2], ""),
    ]
    assert tables.cells_to_html(cells) == _HTML


def _grid(rows, *merged):
    """Cells of a grid of three columns; `merged` are (row, col, row_span, col_span)."""
    covered = {(r + i, c + j) for r, c, rs, cs in merged for i in range(rs) for j in range(cs)}
    single = [(r, c, 1, 1) for r in range(rows) for c in range(3) if (r, c) not in covered]
    return [
        {"row_nums": list(range(r, r + rs)), "column_nums": list(range(c, c + cs))}
        for r, c, rs, cs in [*merged, *single]
    ]


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        pytest.param(_grid(4), 1, id="no merged cells"),
        pytest.param(_grid(4, (0, 1, 1, 2)), 2, id="merged over columns"),
        pytest.param(_grid(6, (0, 0, 3, 1)), 3, id="merged over rows"),
        pytest.param(_grid(6, (0, 1, 1, 2), (1, 1, 1, 2)), 3, id="merged on two levels"),
        pytest.param(_grid(6, (3, 1, 2, 2)), 1, id="merged below the header"),
        pytest.param(_grid(4, *[(r, 1, 1, 2) for r in range(4)]), 1, id="merged in every row"),
        pytest.param(_grid(4, (0, 0, 4, 1)), 0, id="merged over the whole height"),
        pytest.param(_grid(1), 0, id="one row"),
        pytest.param([], 0, id="no cells"),
    ],
)
def test_header_rows_are_told_from_the_merged_cells(cells, expected):
    assert _count_header_rows(cells) == expected


@pytest.mark.parametrize(
    ("chunking_args", "first_row_is_repeated"),
    [({}, True), ({"repeat_table_headers": False}, False)],
)
def test_chunks_of_a_table_without_a_header(fake_lynxtsr, chunking_args, first_row_is_repeated):
    """The first row of data is marked as a header, so chunking repeats it by default."""
    names = ["Filter", "Belt", "Pump", "Hose", "Valve", "Clamp", "Gasket", "Motor", "Fan", "Shaft"]
    rows = [(name, str(310 + i)) for i, name in enumerate(names)]
    boxes = [(100 * c, 20 * r, 100 * c + 100, 20 * r + 20) for r in range(10) for c in range(2)]
    fake_lynxtsr.TableReader.return_value.read.return_value = _Table(
        [_Cell(i // 2, i % 2, 1, 1, box) for i, box in enumerate(boxes)]
    )
    words = [
        (text, (x0 + 10, y0 + 4, x0 + 60, y0 + 16))
        for text, (x0, y0, _, _) in zip([text for row in rows for text in row], boxes)
    ]
    cells = LynxTSRTableAgent().predict(Image.new("RGB", (200, 200)), ocr_tokens=_tokens(words))
    table = Table(
        " ".join(text for text, _ in words),
        metadata=ElementMetadata(text_as_html=tables.cells_to_html(cells)),
    )

    chunks = chunk_elements([table], max_characters=50, **chunking_args)

    assert len(chunks) > 1
    assert chunks[0].text.startswith("Filter 310")
    assert all(("Filter 310" in chunk.text) is first_row_is_repeated for chunk in chunks[1:])
    assert all(any(name in chunk.text for chunk in chunks) for name in names)


def test_predict_keeps_the_grid_when_there_is_no_text(fake_lynxtsr):
    cells = LynxTSRTableAgent().predict(Image.new("RGB", (300, 80)), ocr_tokens=[])

    assert len(cells) == len(_TABLE.cells)
    assert all(c["cell text"] == "" for c in cells)


def test_predict_rejects_what_it_does_not_support(fake_lynxtsr):
    agent = LynxTSRTableAgent()
    image = Image.new("RGB", (300, 80))

    with pytest.raises(ValueError, match="no OCR tokens"):
        agent.predict(image)
    with pytest.raises(ValueError, match="result_format html"):
        agent.predict(image, ocr_tokens=[], result_format="html")


def test_predict_lets_one_thread_use_the_reader_at_a_time(fake_lynxtsr):
    in_use, most_in_use = 0, 0

    def read(_):
        nonlocal in_use, most_in_use
        in_use += 1
        most_in_use = max(most_in_use, in_use)
        time.sleep(0.02)
        in_use -= 1
        return _TABLE

    fake_lynxtsr.TableReader.return_value.read.side_effect = read
    agent = LynxTSRTableAgent()
    image = Image.new("RGB", (300, 80))
    threads = [
        threading.Thread(target=agent.predict, args=(image,), kwargs={"ocr_tokens": _tokens()})
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert most_in_use == 1


def test_threads_that_start_together_get_one_reader(fake_lynxtsr):
    reader = fake_lynxtsr.TableReader.return_value

    def load_slowly():
        time.sleep(0.05)
        return reader

    fake_lynxtsr.TableReader.side_effect = load_slowly
    together = threading.Barrier(8)
    agents = []

    def first_use():
        together.wait()
        agents.append(get_lynxtsr_table_agent())

    threads = [threading.Thread(target=first_use) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(agents) == 8
    assert all(agent is agents[0] for agent in agents)
    fake_lynxtsr.TableReader.assert_called_once_with()


def test_a_failed_load_is_tried_again(fake_lynxtsr):
    reader = fake_lynxtsr.TableReader.return_value
    fake_lynxtsr.TableReader.side_effect = [OSError("no network"), reader]

    with pytest.raises(OSError, match="no network"):
        get_lynxtsr_table_agent()
    agent = get_lynxtsr_table_agent()

    assert agent is get_lynxtsr_table_agent()
    assert fake_lynxtsr.TableReader.call_count == 2


def test_missing_package_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "lynxtsr", None)
    dependency_exists.cache_clear()
    try:
        with pytest.raises(ImportError, match=r"unstructured\[lynxtsr\]"):
            LynxTSRTableAgent()
    finally:
        dependency_exists.cache_clear()


def test_load_tables_agent_uses_table_transformer_by_default(monkeypatch, mocker):
    monkeypatch.delenv("TABLE_STRUCTURE_MODEL", raising=False)
    load_agent = mocker.patch.object(tables, "load_agent")

    assert ocr.load_tables_agent() is tables.tables_agent
    load_agent.assert_called_once_with()


def test_load_tables_agent_uses_one_lynxtsr_agent_when_chosen(monkeypatch, mocker, fake_lynxtsr):
    monkeypatch.setenv("TABLE_STRUCTURE_MODEL", "lynxtsr")
    load_agent = mocker.patch.object(tables, "load_agent")

    agent = ocr.load_tables_agent()

    assert isinstance(agent, LynxTSRTableAgent)
    assert ocr.load_tables_agent() is agent
    load_agent.assert_not_called()


def _page_with_one_table():
    page = MagicMock(spec=PageLayout)
    page.elements_array = LayoutElements(
        element_coords=np.array([[0.0, 0.0, 300.0, 80.0]]),
        texts=np.array([""]),
        element_class_ids=np.array([0]),
        element_class_id_map={0: ElementType.TABLE},
    )
    return page


def _ocr_agent():
    agent = MagicMock(page_layout_supported=True)
    agent.get_layout_from_image.return_value = TextRegions(
        element_coords=np.array([box for _, box in _WORDS], dtype=float),
        texts=np.array([text for text, _ in _WORDS]),
        sources=np.array(["ocr_tesseract"] * len(_WORDS)),
    )
    return agent


def test_unknown_table_model_is_rejected_before_any_ocr(monkeypatch, mocker):
    monkeypatch.setenv("TABLE_STRUCTURE_MODEL", "no-such-model")
    ocr_agent = _ocr_agent()
    mocker.patch.object(ocr.OCRAgent, "get_instance", return_value=ocr_agent)

    with pytest.raises(ValueError, match="'no-such-model' is not supported"):
        ocr.supplement_page_layout_with_ocr(
            page_layout=_page_with_one_table(),
            image=Image.new("RGB", (300, 80)),
            infer_table_structure=True,
        )
    ocr_agent.get_layout_from_image.assert_not_called()


def test_the_table_model_is_ignored_when_tables_are_not_inferred(monkeypatch, mocker):
    monkeypatch.setenv("TABLE_STRUCTURE_MODEL", "no-such-model")
    mocker.patch.object(ocr.OCRAgent, "get_instance", return_value=_ocr_agent())
    page = _page_with_one_table()

    assert ocr.supplement_page_layout_with_ocr(page, Image.new("RGB", (300, 80))) is page


def test_page_tables_are_read_with_lynxtsr(monkeypatch, mocker, fake_lynxtsr):
    monkeypatch.setenv("TABLE_STRUCTURE_MODEL", "lynxtsr")
    monkeypatch.setenv("EXTRACT_TABLE_AS_CELLS", "true")
    mocker.patch.object(ocr.OCRAgent, "get_instance", return_value=_ocr_agent())

    page = ocr.supplement_page_layout_with_ocr(
        page_layout=_page_with_one_table(),
        image=Image.new("RGB", (300, 80)),
        infer_table_structure=True,
    )

    assert page.elements_array.text_as_html[0] == _HTML
    assert page.elements_array.table_as_cells[0][:2] == [
        {"x": 0, "y": 0, "w": 1, "h": 2, "content": "Part"},
        {"x": 1, "y": 0, "w": 2, "h": 1, "content": "2025"},
    ]
