from __future__ import annotations

import base64
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
import requests
from PIL import Image, ImageDraw

from unstructured.partition.utils.constants import OCR_AGENT_MINICPM
from unstructured.partition.utils.ocr_models.minicpm_ocr import OCRAgentMiniCPM

POST = "unstructured.partition.utils.ocr_models.minicpm_ocr.requests.post"


def _response(content: str = "", finish_reason: str | None = "stop") -> MagicMock:
    choice: dict = {"message": {"content": content}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    response = MagicMock()
    response.json.return_value = {"choices": [choice]}
    response.raise_for_status.return_value = None
    return response


@pytest.fixture
def agent(monkeypatch) -> OCRAgentMiniCPM:
    monkeypatch.setenv("MINICPM_OCR_BASE_URL", "http://localhost:8000/v1/")
    monkeypatch.setenv("MINICPM_OCR_API_KEY", "secret")
    monkeypatch.setenv("MINICPM_OCR_MODEL", "minicpm-ocr")
    monkeypatch.setenv("MINICPM_OCR_TIMEOUT", "30")
    monkeypatch.delenv("MINICPM_OCR_PROMPT", raising=False)
    return OCRAgentMiniCPM(language="en")


def test_requires_base_url(monkeypatch):
    monkeypatch.delenv("MINICPM_OCR_BASE_URL", raising=False)

    with pytest.raises(ValueError, match="MINICPM_OCR_BASE_URL"):
        OCRAgentMiniCPM()


def test_get_text_from_image_sends_openai_request(agent):
    image = Image.new("RGB", (4, 4), "white")

    with patch(POST, return_value=_response("  Hello\n")) as post:
        assert agent.get_text_from_image(image) == "Hello"

    args, kwargs = post.call_args
    assert args[0] == "http://localhost:8000/v1/chat/completions"
    assert kwargs["timeout"] == 30
    assert kwargs["headers"]["Authorization"] == "Bearer secret"

    payload = kwargs["json"]
    assert payload["model"] == "minicpm-ocr"
    assert payload["temperature"] == 0
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Text Recognition:"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize(("mode", "png_mode"), [("CMYK", "RGB"), ("RGBA", "RGBA")])
def test_encode_image_preserves_source_pixels(mode, png_mode):
    color = (30, 60, 90, 120)
    image = Image.new(mode, (1, 1), color)

    url = OCRAgentMiniCPM._encode_image(image)

    assert image.mode == mode
    assert image.getpixel((0, 0)) == color
    with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as png:
        assert png.mode == png_mode
        assert png.getpixel((0, 0)) == image.convert(png_mode).getpixel((0, 0))


def test_partition_image_ocr_only_sends_cmyk_jpeg_as_rgb_png(tmp_path, monkeypatch, request):
    pytest.importorskip("unstructured_inference")
    pytest.importorskip("unstructured_pytesseract")
    from unstructured.partition.image import partition_image
    from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

    monkeypatch.setenv("OCR_AGENT", OCR_AGENT_MINICPM)
    monkeypatch.setenv("MINICPM_OCR_BASE_URL", "http://localhost:8000/v1")
    OCRAgent.get_instance.cache_clear()
    request.addfinalizer(OCRAgent.get_instance.cache_clear)
    jpeg = tmp_path / "cmyk.jpg"
    Image.new("CMYK", (20, 10), (0, 255, 0, 0)).save(jpeg)

    with patch(POST, return_value=_response("ocr@example.com")) as post:
        elements = partition_image(filename=str(jpeg), strategy="ocr_only")

    assert [element.text for element in elements] == ["ocr@example.com"]
    post.assert_called_once()
    content = post.call_args.kwargs["json"]["messages"][0]["content"]
    url = content[1]["image_url"]["url"]
    with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as png:
        assert (png.format, png.mode, png.size) == ("PNG", "RGB", (20, 10))


def test_custom_prompt_overrides_default(monkeypatch):
    monkeypatch.setenv("MINICPM_OCR_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setenv("MINICPM_OCR_PROMPT", "Table Recognition:")
    agent = OCRAgentMiniCPM()

    with patch(POST, return_value=_response("ok")) as post:
        agent.get_text_from_image(Image.new("RGB", (2, 2), "white"))

    assert post.call_args.kwargs["json"]["messages"][0]["content"][0]["text"] == (
        "Table Recognition:"
    )


def test_api_key_is_optional(monkeypatch):
    monkeypatch.setenv("MINICPM_OCR_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.delenv("MINICPM_OCR_API_KEY", raising=False)
    agent = OCRAgentMiniCPM()

    with patch(POST, return_value=_response("ok")) as post:
        agent.get_text_from_image(Image.new("RGB", (2, 2), "white"))

    assert "Authorization" not in post.call_args.kwargs["headers"]


def test_http_error_is_wrapped(agent):
    response = MagicMock()
    response.raise_for_status.side_effect = requests.HTTPError("500 Server Error")

    with patch(POST, return_value=response):
        with pytest.raises(RuntimeError, match="MiniCPM OCR request failed"):
            agent.get_text_from_image(Image.new("RGB", (2, 2), "white"))


def test_truncated_completion_is_rejected(agent):
    with patch(POST, return_value=_response("partial text", finish_reason="length")):
        with pytest.raises(RuntimeError, match="incomplete response"):
            agent.get_text_from_image(Image.new("RGB", (2, 2), "white"))


def test_page_layout_is_not_supported(agent):
    assert agent.page_layout_supported is False


def test_unexpected_response_is_wrapped(agent):
    response = MagicMock()
    response.json.return_value = {"choices": []}
    response.raise_for_status.return_value = None

    with patch(POST, return_value=response):
        with pytest.raises(RuntimeError, match="unexpected response"):
            agent.get_text_from_image(Image.new("RGB", (2, 2), "white"))


def test_text_is_sorted(agent):
    assert agent.is_text_sorted() is True


def test_layout_covers_the_whole_image(agent):
    pytest.importorskip("unstructured_inference")

    image = Image.new("RGB", (20, 10), "white")
    with patch(POST, return_value=_response("page text")):
        regions = agent.get_layout_from_image(image)

    assert len(regions) == 1
    # TextRegions only supports slice indexing; single-element indexing raises.
    region = regions.as_list()[0]
    assert region.text == "page text"
    assert (region.bbox.x1, region.bbox.y1, region.bbox.x2, region.bbox.y2) == (0, 0, 20, 10)


def test_layout_elements_make_a_single_request(agent):
    pytest.importorskip("unstructured_inference")

    with patch(POST, return_value=_response("page text")) as post:
        elements = agent.get_layout_elements_from_image(Image.new("RGB", (20, 10), "white"))

    assert post.call_count == 1
    assert elements.texts.tolist() == ["page text"]


def test_full_page_ocr_routes_multi_block_to_individual_crops(agent):
    pytest.importorskip("unstructured_inference")
    from unstructured.partition.pdf_image.ocr import supplement_page_layout_with_ocr
    from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

    page_layout = MagicMock()
    page_layout.elements_array.texts = ["", ""]
    page_layout.elements_array.x1 = [0, 60]
    page_layout.elements_array.y1 = [0, 0]
    page_layout.elements_array.x2 = [50, 100]
    page_layout.elements_array.y2 = [30, 30]

    responses = [_response("first block"), _response("second block")]
    with (
        patch.object(OCRAgent, "get_instance", return_value=agent),
        patch(POST, side_effect=responses) as post,
    ):
        supplement_page_layout_with_ocr(
            page_layout=page_layout,
            image=Image.new("RGB", (100, 40), "white"),
            ocr_agent=OCR_AGENT_MINICPM,
            ocr_mode="entire_page",
        )

    assert page_layout.elements_array.texts == ["first block", "second block"]
    assert post.call_count == 2


def test_minicpm_skips_text_outside_detected_blocks(agent, monkeypatch):
    pytest.importorskip("unstructured_inference")
    from unstructured.partition.pdf_image.ocr import supplement_page_layout_with_ocr
    from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

    monkeypatch.setenv("IMAGE_CROP_PAD", "0")
    image = Image.new("RGB", (120, 60), "white")
    draw = ImageDraw.Draw(image)
    draw.text((4, 4), "first line", fill="black")
    draw.text((4, 34), "missed line", fill="black")

    # The layout detector found only the first line.
    page_layout = MagicMock()
    page_layout.elements_array.texts = [""]
    page_layout.elements_array.x1 = [0]
    page_layout.elements_array.y1 = [0]
    page_layout.elements_array.x2 = [120]
    page_layout.elements_array.y2 = [30]

    with (
        patch.object(OCRAgent, "get_instance", return_value=agent),
        patch.object(agent, "get_text_from_image", return_value="first line") as recognize,
    ):
        supplement_page_layout_with_ocr(page_layout, image, ocr_agent=OCR_AGENT_MINICPM)

    recognize.assert_called_once_with(image.crop((0, 0, 120, 30)))
    assert page_layout.elements_array.texts == ["first line"]


def test_block_ocr_reexamines_invalid_extracted_text(agent):
    pytest.importorskip("unstructured_inference")
    from unstructured.partition.pdf_image.ocr import supplement_page_layout_with_ocr
    from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

    page_layout = MagicMock()
    page_layout.elements_array.texts = ["already extracted", "(cid:42)", ""]
    page_layout.elements_array.x1 = [0, 0, 50]
    page_layout.elements_array.y1 = [0, 0, 0]
    page_layout.elements_array.x2 = [50, 50, 100]
    page_layout.elements_array.y2 = [30, 30, 30]

    responses = [_response("recovered cid"), _response("recovered empty")]
    with (
        patch.object(OCRAgent, "get_instance", return_value=agent),
        patch(POST, side_effect=responses) as post,
    ):
        supplement_page_layout_with_ocr(
            page_layout=page_layout,
            image=Image.new("RGB", (100, 40), "white"),
            ocr_agent=OCR_AGENT_MINICPM,
            ocr_mode="individual_blocks",
        )

    assert page_layout.elements_array.texts == [
        "already extracted",
        "recovered cid",
        "recovered empty",
    ]
    assert post.call_count == 2


@pytest.mark.parametrize("table_options", [{"table_ocr_agent": OCR_AGENT_MINICPM}, {}])
def test_invalid_table_agent_is_rejected_before_primary_ocr(monkeypatch, request, table_options):
    pytest.importorskip("unstructured_inference")
    from unstructured.partition.pdf_image.ocr import supplement_page_layout_with_ocr
    from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent

    monkeypatch.setenv("OCR_AGENT", OCR_AGENT_MINICPM)
    monkeypatch.setenv("MINICPM_OCR_BASE_URL", "http://localhost:8000/v1")
    OCRAgent.get_instance.cache_clear()
    request.addfinalizer(OCRAgent.get_instance.cache_clear)
    page_layout = MagicMock()
    page_layout.elements_array.texts = [""]
    page_layout.elements_array.x1 = [0]
    page_layout.elements_array.y1 = [0]
    page_layout.elements_array.x2 = [20]
    page_layout.elements_array.y2 = [10]

    with patch(POST, side_effect=AssertionError("page OCR started too early")) as post:
        with pytest.raises(ValueError, match="cannot be used for table OCR"):
            supplement_page_layout_with_ocr(
                page_layout=page_layout,
                image=Image.new("RGB", (20, 10), "white"),
                ocr_agent=OCR_AGENT_MINICPM,
                ocr_mode="individual_blocks",
                infer_table_structure=True,
                **table_options,
            )

    post.assert_not_called()
    assert page_layout.elements_array.texts == [""]
