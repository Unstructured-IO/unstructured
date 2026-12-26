from __future__ import annotations

import base64
from io import BytesIO
from typing import TYPE_CHECKING, Optional

import requests

from unstructured.logger import logger, trace_logger
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import Source
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

if TYPE_CHECKING:
    from PIL import Image as PILImage
    from unstructured_inference.inference.elements import TextRegions
    from unstructured_inference.inference.layoutelement import LayoutElements


class OCRAgentMiniCPM(OCRAgent):
    """OCR service implementation for a MiniCPM-OCR OpenAI-compatible endpoint.

    With ``hi_res``, MiniCPM receives only crops of detected layout blocks that
    need OCR. If the layout detector misses a line and it falls outside every
    crop, MiniCPM never sees it and the line can be missing from the output.

    Set ``OCR_AGENT`` to the class path for ``ocr_only`` or ``hi_res``.
    To select MiniCPM for a single ``hi_res`` call, pass it explicitly:

        partition_pdf(..., strategy="hi_res", ocr_agent=OCR_AGENT_MINICPM)

    When ``OCR_AGENT`` selects MiniCPM and table extraction is enabled,
    pass a spatial agent such as ``OCR_AGENT_TESSERACT`` for ``table_ocr_agent``.
    Set ``MINICPM_OCR_BASE_URL`` to the service's OpenAI-compatible base URL.
    """

    page_layout_supported = False

    def __init__(self, language: Optional[str] = None) -> None:
        self.language = language
        self.base_url = env_config.MINICPM_OCR_BASE_URL.rstrip("/")
        if not self.base_url:
            raise ValueError(
                "MINICPM_OCR_BASE_URL is not set. Point it at an OpenAI-compatible "
                "MiniCPM-OCR endpoint, for example http://localhost:8000/v1."
            )
        self.model = env_config.MINICPM_OCR_MODEL
        self.api_key = env_config.MINICPM_OCR_API_KEY
        self.timeout = env_config.MINICPM_OCR_TIMEOUT
        self.prompt = env_config.MINICPM_OCR_PROMPT
        logger.info(f"Using MiniCPM-OCR at {self.base_url} with model {self.model}")

    def is_text_sorted(self) -> bool:
        return True

    def get_text_from_image(self, image: PILImage.Image) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self.prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": self._encode_image(image)},
                        },
                    ],
                }
            ],
            "temperature": 0,
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(f"MiniCPM OCR request failed: {exc}") from exc

        try:
            choice = body["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"MiniCPM OCR returned an unexpected response: {body!r}") from exc

        finish_reason = choice.get("finish_reason")
        if finish_reason not in (None, "", "stop"):
            raise RuntimeError(
                f"MiniCPM OCR returned an incomplete response (finish_reason={finish_reason!r})"
            )
        return (content or "").strip()

    def get_layout_from_image(self, image: PILImage.Image) -> TextRegions:
        trace_logger.detail("Processing entire page OCR with MiniCPM-OCR...")
        from unstructured_inference.inference.elements import TextRegions

        from unstructured.partition.pdf_image.inference_utils import (
            build_text_region_from_coords,
        )

        text = self.get_text_from_image(image)
        width, height = image.size
        region = build_text_region_from_coords(
            0,
            0,
            width,
            height,
            text=text,
            source=Source.OCR_MINICPM,
        )
        return TextRegions.from_list([region])

    def get_layout_elements_from_image(self, image: PILImage.Image) -> LayoutElements:
        from unstructured.partition.pdf_image.inference_utils import (
            build_layout_elements_from_ocr_regions,
        )

        ocr_regions = self.get_layout_from_image(image)
        # build_layout_elements_from_ocr_regions only consumes ocr_text when
        # group_by_ocr_text is True; reuse the recognized region texts instead of
        # sending a second identical request for the same page.
        ocr_text = "\n".join(text for text in ocr_regions.texts if text)
        return build_layout_elements_from_ocr_regions(
            ocr_regions=ocr_regions,
            ocr_text=ocr_text,
            group_by_ocr_text=False,
        )

    @staticmethod
    def _encode_image(image: PILImage.Image) -> str:
        if image.mode == "I":
            # PNG stores integer grayscale at up to 16 bits.
            image = image.convert("I;16")
        elif image.mode not in {"1", "L", "LA", "P", "I;16", "I;16B", "RGB", "RGBA"}:
            if image.mode == "La":
                # Pillow needs straight alpha before converting premultiplied grayscale to RGB.
                image = image.convert("LA")
            image = image.convert("RGB")
        with BytesIO() as buffer:
            image.save(buffer, format="PNG")
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
