from __future__ import annotations

import os
import tempfile
from collections.abc import Generator
from contextlib import closing
from typing import IO, TYPE_CHECKING, List, Optional, cast

from PIL import Image as PILImage
from PIL import ImageSequence

from unstructured.logger import logger
from unstructured.partition.common.common import copy_file_to_stream
from unstructured.partition.common.lang import tesseract_to_paddle_language
from unstructured.partition.pdf_image.analysis.layout_dump import OCRLayoutDumper
from unstructured.partition.pdf_image.ocr_layout import (
    aggregate_ocr_text_by_block as aggregate_ocr_text_by_block,
)
from unstructured.partition.pdf_image.ocr_layout import (
    merge_out_layout_with_ocr_layout,
)
from unstructured.partition.pdf_image.ocr_layout import (
    supplement_layout_with_ocr_elements as supplement_layout_with_ocr_elements,
)
from unstructured.partition.pdf_image.ocr_tables import (
    get_table_tokens as get_table_tokens,
)
from unstructured.partition.pdf_image.ocr_tables import (
    supplement_element_with_table_extraction,
)
from unstructured.partition.pdf_image.pdf_image_utils import convert_pdf_to_image, valid_text
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import OCR_AGENT_PADDLE, OCRMode
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent
from unstructured.telemetry import mark_partition_ocr_used
from unstructured.utils import requires_dependencies

if TYPE_CHECKING:
    from unstructured_inference.inference.elements import TextRegion, TextRegions
    from unstructured_inference.inference.layout import DocumentLayout, PageLayout


def process_data_with_ocr(
    data: bytes | IO[bytes],
    out_layout: "DocumentLayout",
    extracted_layout: List[List["TextRegion"]],
    is_image: bool = False,
    infer_table_structure: bool = False,
    ocr_agent: Optional[str] = None,
    ocr_languages: str = "eng",
    ocr_mode: str = OCRMode.FULL_PAGE.value,
    pdf_image_dpi: int = env_config.PDF_RENDER_DPI,
    ocr_layout_dumper: Optional[OCRLayoutDumper] = None,
    password: Optional[str] = None,
    table_ocr_agent: Optional[str] = None,
    image_paths: Optional[List[str]] = None,
) -> "DocumentLayout":
    """Supplement a PDF or image layout from bytes or a binary stream.

    Pass pre-rendered pages in ``image_paths`` to avoid rendering the PDF again.
    Page and table OCR each default to ``OCR_AGENT`` when their argument is omitted.
    """
    with tempfile.TemporaryDirectory() as tmp_dir_path:
        tmp_file_path = os.path.join(tmp_dir_path, "tmp_file")
        with open(tmp_file_path, "wb") as tmp_file:
            copy_file_to_stream(data, tmp_file)

        return process_file_with_ocr(
            filename=tmp_file_path,
            out_layout=out_layout,
            extracted_layout=extracted_layout,
            is_image=is_image,
            infer_table_structure=infer_table_structure,
            ocr_agent=ocr_agent,
            ocr_languages=ocr_languages,
            ocr_mode=ocr_mode,
            pdf_image_dpi=pdf_image_dpi,
            ocr_layout_dumper=ocr_layout_dumper,
            password=password,
            table_ocr_agent=table_ocr_agent,
            image_paths=image_paths,
        )


def _page_images(
    filename: str,
    is_image: bool,
    dpi: int,
    password: Optional[str],
    image_paths: Optional[List[str]],
) -> Generator[PILImage.Image, None, None]:
    """Yield images in page order, reusing already rendered PDF pages when supplied."""
    if is_image:
        with PILImage.open(filename) as images:
            image_format = images.format
            for frame in ImageSequence.Iterator(images):
                image = frame.convert("RGB")
                image.format = image_format
                yield image
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        if image_paths is None:
            rendered = convert_pdf_to_image(
                filename, dpi=dpi, output_folder=temp_dir, path_only=True, password=password
            )
            image_paths = cast(List[str], rendered)
        for image_path in image_paths:
            with PILImage.open(image_path) as image:
                yield image


@requires_dependencies("unstructured_inference")
def process_file_with_ocr(
    filename: str,
    out_layout: "DocumentLayout",
    extracted_layout: List[TextRegions],
    is_image: bool = False,
    infer_table_structure: bool = False,
    ocr_agent: Optional[str] = None,
    ocr_languages: str = "eng",
    ocr_mode: str = OCRMode.FULL_PAGE.value,
    pdf_image_dpi: int = env_config.PDF_RENDER_DPI,
    ocr_layout_dumper: Optional[OCRLayoutDumper] = None,
    password: Optional[str] = None,
    table_ocr_agent: Optional[str] = None,
    image_paths: Optional[List[str]] = None,
) -> "DocumentLayout":
    """Supplement each input page with OCR, using the configured agent for omitted arguments."""
    from unstructured_inference.inference.layout import DocumentLayout

    images = _page_images(filename, is_image, pdf_image_dpi, password, image_paths)
    try:
        with closing(images):
            pages = [
                supplement_page_layout_with_ocr(
                    page_layout=out_layout.pages[i],
                    image=image,
                    infer_table_structure=infer_table_structure,
                    ocr_agent=ocr_agent,
                    ocr_languages=ocr_languages,
                    ocr_mode=ocr_mode,
                    extracted_regions=extracted_layout[i] if i < len(extracted_layout) else None,
                    ocr_layout_dumper=ocr_layout_dumper,
                    table_ocr_agent=table_ocr_agent,
                )
                for i, image in enumerate(images)
            ]
        return DocumentLayout.from_pages(pages)
    except Exception as exc:
        if os.path.isdir(filename) or os.path.isfile(filename):
            raise
        raise FileNotFoundError(f'File "{filename}" not found!') from exc


def _load_agent(module: str, language: str) -> OCRAgent:
    if module == OCR_AGENT_PADDLE:
        language = tesseract_to_paddle_language(language)
    return OCRAgent.get_instance(ocr_agent_module=module, language=language)


def _table_agent(module: Optional[str], language: str) -> OCRAgent:
    if module is None:
        module = OCRAgent.get_configured_ocr_agent_module()
    agent = _load_agent(module, language)
    if not agent.page_layout_supported:
        raise ValueError(
            f"OCR agent {module} cannot be used for table OCR: it does not "
            "return text regions with coordinates, so table tokens would lose the "
            "locations needed to assign text to cells. Use a spatial OCR agent such "
            "as tesseract or paddle for `table_ocr_agent`."
        )
    return agent


def _recognize_blocks(page_layout: PageLayout, image: PILImage.Image, agent: OCRAgent) -> None:
    elements = page_layout.elements_array
    for i, text in enumerate(elements.texts):
        # Agents without layout support cannot recover invalid text in the full-page merge.
        if text and (agent.page_layout_supported or valid_text(text)):
            continue
        padding = env_config.IMAGE_CROP_PAD
        cropped_image = image.crop(
            (
                elements.x1[i] - padding,
                elements.y1[i] - padding,
                elements.x2[i] + padding,
                elements.y2[i] + padding,
            ),
        )
        mark_partition_ocr_used()
        elements.texts[i] = agent.get_text_from_image(cropped_image)


def _recognize_page(
    page_layout: PageLayout,
    image: PILImage.Image,
    agent: OCRAgent,
    ocr_mode: str,
    ocr_layout_dumper: Optional[OCRLayoutDumper],
) -> None:
    if ocr_mode == OCRMode.FULL_PAGE.value:
        mark_partition_ocr_used()
        ocr_layout = agent.get_layout_from_image(image)
        if ocr_layout_dumper:
            ocr_layout_dumper.add_ocred_page(ocr_layout.as_list())
        page_layout.elements_array = merge_out_layout_with_ocr_layout(
            out_layout=page_layout.elements_array,
            ocr_layout=ocr_layout,
        )
    elif ocr_mode == OCRMode.INDIVIDUAL_BLOCKS.value:
        _recognize_blocks(page_layout, image, agent)
    else:
        raise ValueError(
            "Invalid OCR mode. Parameter `ocr_mode` "
            "must be set to `entire_page` or `individual_blocks`.",
        )


@requires_dependencies("unstructured_inference")
def supplement_page_layout_with_ocr(
    page_layout: "PageLayout",
    image: PILImage.Image,
    infer_table_structure: bool = False,
    ocr_agent: Optional[str] = None,
    ocr_languages: str = "eng",
    ocr_mode: str = OCRMode.FULL_PAGE.value,
    extracted_regions: Optional[TextRegions] = None,
    ocr_layout_dumper: Optional[OCRLayoutDumper] = None,
    table_ocr_agent: Optional[str] = None,
) -> "PageLayout":
    """Apply page OCR and optionally extract tables with a spatial OCR agent."""
    if ocr_agent is None:
        ocr_agent = OCRAgent.get_configured_ocr_agent_module()
    agent = _load_agent(ocr_agent, ocr_languages)
    table_agent = _table_agent(table_ocr_agent, ocr_languages) if infer_table_structure else None

    if ocr_mode == OCRMode.FULL_PAGE.value and not agent.page_layout_supported:
        logger.warning(
            "OCR agent %s does not return page layout; using individual-block OCR",
            ocr_agent,
        )
        ocr_mode = OCRMode.INDIVIDUAL_BLOCKS.value

    _recognize_page(page_layout, image, agent, ocr_mode, ocr_layout_dumper)
    if table_agent is not None:
        from unstructured_inference.models import tables

        tables.load_agent()
        if tables.tables_agent is None:
            raise RuntimeError("Unable to load table extraction agent.")
        page_layout.elements_array = supplement_element_with_table_extraction(
            elements=page_layout.elements_array,
            image=image,
            tables_agent=tables.tables_agent,
            ocr_agent=table_agent,
            extracted_regions=extracted_regions,
        )
    return page_layout
