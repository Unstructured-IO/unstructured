"""LynxTSR as an optional table structure model for the `hi_res` strategy."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Optional

from unstructured.utils import requires_dependencies

if TYPE_CHECKING:
    from PIL import Image as PILImage


class LynxTSRTableAgent:
    """Reads the rows, columns and merged cells of a table image with LynxTSR.

    It takes the place of `unstructured_inference`'s `tables_agent` in the table step: `predict`
    takes the same image and OCR tokens and returns cells in the same format. The OCR agent still
    reads the text, and each token goes to a cell by the same overlap rule.

    LynxTSR does not predict which rows are headers, so they are told from the merged cells: see
    `_count_header_rows`. In a table without a header, the first row of data is marked as one. When
    such a table is split into chunks, `repeat_table_headers=True` (the default) repeats that row in
    every later chunk. Pass `repeat_table_headers=False` to keep it in the first chunk only.

    The model is two ONNX files, `eyes_splitter.onnx` (44 MB) and `head.onnx` (4 MB), trained and
    published by the author of LynxTSR under Apache-2.0, like the package:
    https://huggingface.co/torvexlabs/lynxtsr. Its backbone and neck are derived from SLANet+
    (PaddleOCR, Apache-2.0). The package downloads the files on first use, or takes them from the
    folder named by `LYNXTSR_WEIGHTS`, and stops when their SHA-256 is not the one it was released
    with.
    """

    @requires_dependencies("lynxtsr", extras="lynxtsr")
    def __init__(self) -> None:
        from lynxtsr import TableReader

        self._reader = TableReader()
        # A reader reuses its buffers between calls, so only one thread can use it at a time.
        self._lock = threading.Lock()

    def predict(
        self,
        x: PILImage.Image,
        ocr_tokens: Optional[list[dict[str, Any]]] = None,
        result_format: str = "cells",
    ) -> list[dict[str, Any]]:
        """Predict the cells of the table in `x` and fill them with the text of `ocr_tokens`.

        `ocr_tokens` are the dictionaries made by `get_table_tokens`, with boxes in pixels of `x`.
        """
        from unstructured_inference.models.table_postprocess import (
            extract_text_from_spans,
            slot_into_containers,
        )

        if ocr_tokens is None:
            raise ValueError("Cannot predict table structure with no OCR tokens")
        if result_format != "cells":
            raise ValueError(f'result_format {result_format} is not supported, only "cells" is')

        with self._lock:
            table = self._reader.read(x)

        cells: list[dict[str, Any]] = [
            {
                "bbox": [float(edge) for edge in cell.box],
                "row_nums": list(range(cell.row, cell.row + cell.row_span)),
                "column_nums": list(range(cell.col, cell.col + cell.col_span)),
                "projected row header": False,
            }
            for cell in table.cells
        ]
        header_rows = _count_header_rows(cells)
        # Same arguments as the default model's own final text assignment.
        tokens_by_cell, _, _ = slot_into_containers(
            cells, ocr_tokens, overlap_threshold=0.001, forced_assignment=False
        )
        for cell, token_nums in zip(cells, tokens_by_cell):
            spans = [ocr_tokens[num] for num in token_nums]
            cell["column header"] = cell["row_nums"][0] < header_rows
            cell["cell text"] = extract_text_from_spans(spans, remove_integer_superscripts=False)
            cell["spans"] = spans
        return cells


def _count_header_rows(cells: list[dict[str, Any]]) -> int:
    """How many rows at the top are headers, told from the merged cells.

    The top row is a header. A header cell merged over several rows brings in every row it covers,
    and one merged over several columns brings in the row under it, which names those columns.
    A header longer than half of the table is not believed: only the top row is kept, or no row
    when one of its cells reaches into the rows below, as a header cell cannot leave the header.
    """
    row_count = max((cell["row_nums"][-1] + 1 for cell in cells), default=0)
    header_rows, reached = 0, 1
    while reached > header_rows:
        header_rows = reached
        for cell in cells:
            if cell["row_nums"][0] < header_rows:
                under = 2 if len(cell["column_nums"]) > 1 else 1
                reached = max(reached, cell["row_nums"][-1] + 1, cell["row_nums"][0] + under)
    if header_rows * 2 <= row_count:
        return header_rows
    top_row_stands_alone = row_count > 1 and all(
        len(cell["row_nums"]) == 1 for cell in cells if cell["row_nums"][0] == 0
    )
    return 1 if top_row_stands_alone else 0


_agent: Optional[LynxTSRTableAgent] = None
_agent_lock = threading.Lock()


def get_lynxtsr_table_agent() -> LynxTSRTableAgent:
    """The process-wide agent, created on first use.

    Threads that ask for it at the same time wait for the one that loads the model. When loading
    fails nothing is kept, so the next call tries again.
    """
    global _agent
    if _agent is None:
        with _agent_lock:
            if _agent is None:
                _agent = LynxTSRTableAgent()
    return _agent
