from __future__ import annotations

from typing import TYPE_CHECKING, Any, List, Optional

import numpy as np
from PIL import Image as PILImage

from unstructured.documents.elements import ElementType
from unstructured.metrics.table.table_formats import SimpleTableCell
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent
from unstructured.telemetry import mark_partition_ocr_used, mark_partition_table_extraction
from unstructured.utils import requires_dependencies

if TYPE_CHECKING:
    from unstructured_inference.inference.elements import TextRegions
    from unstructured_inference.inference.layoutelement import LayoutElements
    from unstructured_inference.models.tables import UnstructuredTableTransformerModel


@requires_dependencies("unstructured_inference")
def supplement_element_with_table_extraction(
    elements: LayoutElements,
    image: PILImage.Image,
    tables_agent: UnstructuredTableTransformerModel,
    ocr_agent: OCRAgent,
    extracted_regions: Optional[TextRegions] = None,
) -> LayoutElements:
    """Add table HTML and, when enabled, cell metadata to detected tables."""
    from unstructured_inference.models.tables import cells_to_html

    table_id = {v: k for k, v in elements.element_class_id_map.items()}.get(ElementType.TABLE)
    if table_id is None:
        return elements

    table_ele_indices = np.where(elements.element_class_ids == table_id)[0]
    table_elements = elements.slice(table_ele_indices)
    padding = env_config.TABLE_IMAGE_CROP_PAD
    for i, (x1, y1, x2, y2) in enumerate(table_elements.element_coords):
        index = table_ele_indices[i]
        cropped_image = image.crop((x1 - padding, y1 - padding, x2 + padding, y2 + padding))
        table_tokens = get_table_tokens(table_element_image=cropped_image, ocr_agent=ocr_agent)
        mark_partition_table_extraction()
        tatr_cells = tables_agent.predict(
            cropped_image, ocr_tokens=table_tokens, result_format="cells"
        )
        elements.text_as_html[index] = "" if tatr_cells == "" else cells_to_html(tatr_cells)
        if env_config.EXTRACT_TABLE_AS_CELLS:
            elements.table_as_cells[index] = [
                SimpleTableCell.from_table_transformer_cell(cell).to_dict() for cell in tatr_cells
            ]

    return elements


def get_table_tokens(
    table_element_image: PILImage.Image,
    ocr_agent: OCRAgent,
) -> List[dict[str, Any]]:
    """Get OCR tokens from either paddleocr or tesseract"""

    mark_partition_ocr_used()
    ocr_layout = ocr_agent.get_layout_from_image(image=table_element_image)
    table_tokens = []
    for i, text in enumerate(ocr_layout.texts):
        table_tokens.append(
            {
                "bbox": [
                    ocr_layout.x1[i],
                    ocr_layout.y1[i],
                    ocr_layout.x2[i],
                    ocr_layout.y2[i],
                ],
                "text": text,
                # 'table_tokens' is a list of tokens
                # Need to be in a relative reading order
                "span_num": i,
                "line_num": 0,
                "block_num": 0,
            }
        )

    return table_tokens
