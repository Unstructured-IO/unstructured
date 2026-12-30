from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING, Optional

from google.cloud.vision import Image, ImageAnnotatorClient, ImageContext, Paragraph, TextAnnotation

from unstructured.logger import logger, trace_logger
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import Source
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

if TYPE_CHECKING:
    from PIL import Image as PILImage
    from unstructured_inference.inference.elements import TextRegion, TextRegions
    from unstructured_inference.inference.layoutelement import LayoutElements


def _as_png_bytes(image: PILImage.Image) -> bytes:
    """Encode a page without mutating it, converting non-PNG color modes to RGB first."""
    with BytesIO() as buffer:
        if image.mode in {"CMYK", "RGBX", "YCbCr", "HSV"}:
            with image.convert("RGB") as rgb_image:
                rgb_image.save(buffer, format="PNG")
        else:
            image.save(buffer, format="PNG")
        return buffer.getvalue()


class OCRAgentGoogleVision(OCRAgent):
    """OCR service implementation for Google Vision API."""

    def __init__(self, language: Optional[str] = None) -> None:
        self.language = language
        client_options = {}
        api_endpoint = env_config.GOOGLEVISION_API_ENDPOINT
        if api_endpoint:
            logger.info(f"Using Google Vision OCR with endpoint {api_endpoint}")
            client_options["api_endpoint"] = api_endpoint
        else:
            logger.info("Using Google Vision OCR with default endpoint")
        self.client = ImageAnnotatorClient(client_options=client_options)

    def is_text_sorted(self) -> bool:
        return True

    def get_text_from_image(self, image: PILImage.Image) -> str:
        return self._detect_document(image).text

    def _detect_document(self, image: PILImage.Image) -> TextAnnotation:
        """Request OCR once and reject service errors before interpreting the annotation."""
        # -- Tesseract codes like "spa+spa_old" or "chi_sim" are not valid hints, and Google Vision
        # -- can reject a request that has one. It detects the language itself without a hint.
        has_valid_hint = self.language and not any(char in self.language for char in "+_")
        image_context = ImageContext(language_hints=[self.language]) if has_valid_hint else None
        response = self.client.document_text_detection(
            image=Image(content=_as_png_bytes(image)), image_context=image_context
        )
        if response.error.code:
            raise RuntimeError(
                f"Google Vision OCR failed ({response.error.code}): {response.error.message}"
            )
        document = response.full_text_annotation
        assert isinstance(document, TextAnnotation)
        return document

    def get_layout_from_image(self, image: PILImage.Image) -> TextRegions:
        trace_logger.detail("Processing entire page OCR with Google Vision API...")
        document = self._detect_document(image)
        regions = self._parse_regions(document)
        return regions

    def get_layout_elements_from_image(self, image: PILImage.Image) -> LayoutElements:
        from unstructured.partition.pdf_image.inference_utils import (
            build_layout_elements_from_ocr_regions,
        )

        document = self._detect_document(image)
        ocr_regions = self._parse_regions(document)
        return build_layout_elements_from_ocr_regions(
            ocr_regions=ocr_regions,
            ocr_text=document.text,
            group_by_ocr_text=False,
        )

    def _parse_regions(self, ocr_data: TextAnnotation) -> TextRegions:
        from unstructured_inference.inference.elements import TextRegions

        from unstructured.partition.pdf_image.inference_utils import build_text_region_from_coords

        text_regions: list[TextRegion] = []
        for page_idx, page in enumerate(ocr_data.pages):
            for block in page.blocks:
                for paragraph in block.paragraphs:
                    vertices = paragraph.bounding_box.vertices
                    # Vertex order follows the text's orientation, not the image axes. Taking
                    # only opposite corners crops rotated text and reverses 180-degree boxes.
                    x1, y1 = min(v.x for v in vertices), min(v.y for v in vertices)
                    x2, y2 = max(v.x for v in vertices), max(v.y for v in vertices)
                    text_region = build_text_region_from_coords(
                        x1,
                        y1,
                        x2,
                        y2,
                        text=self._get_text_from_paragraph(paragraph),
                        source=Source.OCR_GOOGLEVISION,
                    )
                    text_regions.append(text_region)
        return TextRegions.from_list(text_regions)

    def _get_text_from_paragraph(self, paragraph: Paragraph) -> str:
        """Retain every symbol, applying the response's leading or trailing break hints."""
        breaks = TextAnnotation.DetectedBreak.BreakType
        separators = {
            breaks.SPACE: " ",
            breaks.SURE_SPACE: " ",
            breaks.EOL_SURE_SPACE: " ",
            breaks.HYPHEN: "-\n",
            breaks.LINE_BREAK: "\n",
        }
        parts: list[str] = []
        for word in paragraph.words:
            for symbol in word.symbols:
                detected_break = symbol.property.detected_break
                separator = separators.get(detected_break.type_, "")
                if detected_break.is_prefix:
                    parts.append(separator)
                parts.append(symbol.text)
                if not detected_break.is_prefix:
                    parts.append(separator)
        return "".join(parts).rstrip()
