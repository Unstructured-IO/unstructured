from __future__ import annotations

import base64
import contextlib
import importlib
import io
import json
import logging
import math
import os
import tempfile
import time
import zlib
from dataclasses import dataclass
from importlib import reload
from pathlib import Path
from tempfile import SpooledTemporaryFile
from types import SimpleNamespace
from unittest import mock

import pytest
from pdf2image.exceptions import PDFPageCountError
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfminer.pdfpage import PDFPage
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.errors import LimitReachedError
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NullObject,
)
from pytest_mock import MockFixture
from unstructured_inference.inference import layout, pdf_image
from unstructured_inference.inference.elements import Rectangle
from unstructured_inference.inference.layout import DocumentLayout, PageLayout
from unstructured_inference.inference.layoutelement import LayoutElement

from test_unstructured.unit_utils import (
    assert_round_trips_through_JSON,
    example_doc_path,
    pdf_language_doc_path,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import (
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    ElementType,
    Footer,
    Header,
    ListItem,
    NarrativeText,
    Table,
    Text,
    Title,
)
from unstructured.errors import PageCountExceededError, UnprocessableEntityError
from unstructured.nlp import tokenize
from unstructured.partition import pdf, strategies
from unstructured.partition.auto import partition
from unstructured.partition.pdf_image import ocr, pdf_image_utils, pdfminer_processing
from unstructured.partition.pdf_image.pdfminer_processing import get_uris_from_annots
from unstructured.partition.pdf_image.pdfminer_utils import (
    CustomPDFPageInterpreter,
    PagesToSkip,
    PDFMinerConfig,
)
from unstructured.partition.utils import config as partition_config
from unstructured.partition.utils.constants import (
    OCR_AGENT_MINICPM,
    OCR_AGENT_PADDLE,
    OCR_AGENT_TESSERACT,
    SORT_MODE_BASIC,
    SORT_MODE_DONT,
    SORT_MODE_XY_CUT,
    UNSTRUCTURED_INCLUDE_DEBUG_METADATA,
    PartitionStrategy,
)


class MockResponse:
    def __init__(self, status_code, response):
        self.status_code = status_code
        self.response = response

    def json(self):
        return self.response


def mock_healthy_get(url, **kwargs):
    return MockResponse(status_code=200, response={})


def mock_unhealthy_get(url, **kwargs):
    return MockResponse(status_code=500, response={})


def mock_unsuccessful_post(url, **kwargs):
    return MockResponse(status_code=500, response={})


def mock_successful_post(url, **kwargs):
    response = {
        "pages": [
            {
                "number": 0,
                "elements": [
                    {"type": "Title", "text": "Charlie Brown and the Great Pumpkin"},
                ],
            },
            {
                "number": 1,
                "elements": [{"type": "Title", "text": "A Charlie Brown Christmas"}],
            },
        ],
    }
    return MockResponse(status_code=200, response=response)


class MockPageLayout(layout.PageLayout):
    def __init__(self, number: int, image: Image):
        self.number = number
        self.image = image
        self.image_metadata = {"width": 10, "height": 10}
        self.detection_model = None
        self.elements = [
            layout.LayoutElement.from_coords(
                type="Title",
                x1=0.0,
                y1=0.0,
                x2=2.0,
                y2=2.0,
                text="Charlie Brown and the Great Pumpkin",
            ),
        ]
        self.elements_array = layout.LayoutElements.from_list(self.elements)


class MockSinglePageLayout(layout.PageLayout):
    def __init__(self, number: int, image: Image.Image):
        self.number = number
        self.image = image
        self.image_metadata = {"width": 10, "height": 10}

    @property
    def elements(self):
        return [
            LayoutElement(
                type="Headline",
                text="Charlie Brown and the Great Pumpkin",
                bbox=Rectangle(None, None, None, None),
            ),
            LayoutElement(
                type="Subheadline",
                text="The Beginning",
                bbox=Rectangle(None, None, None, None),
            ),
            LayoutElement(
                type="Text",
                text="This time Charlie Brown had it really tricky...",
                bbox=Rectangle(None, None, None, None),
            ),
            LayoutElement(
                type="Title",
                text="Another book title in the same page",
                bbox=Rectangle(None, None, None, None),
            ),
        ]

    @property
    def elements_array(self):
        return layout.LayoutElements.from_list(self.elements)


class MockDocumentLayout(layout.DocumentLayout):
    @property
    def pages(self):
        return [
            MockPageLayout(number=0, image=Image.new("1", (1, 1))),
            MockPageLayout(number=1, image=Image.new("1", (1, 1))),
        ]


class MockSinglePageDocumentLayout(layout.DocumentLayout):
    @property
    def pages(self):
        return [
            MockSinglePageLayout(number=1, image=Image.new("1", (1, 1))),
        ]


@pytest.mark.parametrize(
    ("filename", "file"),
    [
        (example_doc_path("pdf/layout-parser-paper-fast.pdf"), None),
        (None, b"0000"),
    ],
)
def test_partition_pdf_local(monkeypatch, filename, file):
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: False)
    monkeypatch.setattr(
        layout,
        "process_data_with_model",
        lambda *args, **kwargs: MockDocumentLayout(),
    )
    monkeypatch.setattr(
        layout,
        "process_file_with_model",
        lambda *args, **kwargs: MockDocumentLayout(),
    )
    monkeypatch.setattr(
        pdfminer_processing,
        "process_data_with_pdfminer",
        lambda *args, **kwargs: MockDocumentLayout(),
    )
    monkeypatch.setattr(
        pdfminer_processing,
        "process_file_with_pdfminer",
        lambda *args, **kwargs: MockDocumentLayout(),
    )
    monkeypatch.setattr(
        ocr,
        "process_data_with_ocr",
        lambda *args, **kwargs: MockDocumentLayout(),
    )
    monkeypatch.setattr(
        ocr,
        "process_file_with_ocr",
        lambda *args, **kwargs: MockDocumentLayout(),
    )

    partition_pdf_response = pdf._partition_pdf_or_image_local(filename, file)
    assert partition_pdf_response[0].text == "Charlie Brown and the Great Pumpkin"


def test_partition_pdf_local_raises_with_no_filename():
    with pytest.raises((FileNotFoundError, PDFPageCountError, TypeError, ValueError)):
        pdf._partition_pdf_or_image_local(filename="", file=None, is_image=False)


def _layout_with_rotation_corrections(corrections):
    """Build a minimal document-layout stub whose pages carry ``pdf_rotation_correction``."""
    return SimpleNamespace(pages=[SimpleNamespace(image_metadata=meta) for meta in corrections])


def test_rotation_corrections_from_layout_reads_metadata():
    """The main path: per-page corrections recorded by unstructured-inference are surfaced."""
    document_layout = _layout_with_rotation_corrections(
        [{"pdf_rotation_correction": 90}, {"pdf_rotation_correction": 270}]
    )
    assert pdf._rotation_corrections_from_layout(document_layout) == [90, 270]


def test_rotation_corrections_from_layout_defaults_to_zero_on_missing_metadata():
    """The default path: missing or empty image metadata yields a 0 (no-op) correction."""
    document_layout = _layout_with_rotation_corrections([None, {}, {"width": 10, "height": 10}])
    assert pdf._rotation_corrections_from_layout(document_layout) == [0, 0, 0]


@pytest.mark.parametrize(
    ("file_arg", "model_target", "pdfminer_target"),
    [
        (None, "process_file_with_model", "process_file_with_pdfminer"),
        (b"0000", "process_data_with_model", "process_data_with_pdfminer"),
    ],
)
def test_partition_pdf_local_threads_rotation_corrections_into_pdfminer(
    monkeypatch, file_arg, model_target, pdfminer_target
):
    """Both branches of `_partition_pdf_or_image_local` forward the page rotation
    corrections derived from the inferred layout into the pdfminer extraction call."""

    rotated_layout = _layout_with_rotation_corrections(
        [{"pdf_rotation_correction": 90}, {"pdf_rotation_correction": 0}]
    )
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: False)
    monkeypatch.setattr(layout, model_target, lambda *a, **k: rotated_layout)

    captured = {}

    def _capture_pdfminer(*args, **kwargs):
        captured["rotation_corrections"] = kwargs.get("rotation_corrections")
        return ([], [])

    monkeypatch.setattr(pdfminer_processing, pdfminer_target, _capture_pdfminer)
    monkeypatch.setattr(
        pdfminer_processing, "merge_inferred_with_extracted_layout", lambda **k: rotated_layout
    )
    monkeypatch.setattr(ocr, "process_file_with_ocr", lambda *a, **k: MockDocumentLayout())
    monkeypatch.setattr(ocr, "process_data_with_ocr", lambda *a, **k: MockDocumentLayout())

    pdf._partition_pdf_or_image_local(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        file=file_arg,
        pdf_text_extractable=True,
    )

    assert captured["rotation_corrections"] == [90, 0]


def _stub_page_render(monkeypatch, render):
    """Replace the page render `hi_res` looks up on `pdf_image_utils`.

    The analysis module binds the renderer by name when it is first imported, so it is imported
    before the stub goes in and keeps the real one.
    """
    importlib.import_module("unstructured.partition.pdf_image.analysis.bbox_visualisation")
    monkeypatch.setattr(pdf_image_utils, "convert_pdf_to_image", render)


@pytest.mark.parametrize(
    ("file_arg", "model_target", "pdfminer_target", "ocr_target"),
    [
        (None, "process_file_with_model", "process_file_with_pdfminer", "process_file_with_ocr"),
        (
            b"0000",
            "process_data_with_model",
            "process_data_with_pdfminer",
            "process_data_with_ocr",
        ),
    ],
)
def test_partition_pdf_local_renders_pages_once_and_shares_them(
    monkeypatch, file_arg, model_target, pdfminer_target, ocr_target
):
    """The PDF is rendered a single time and the page images reach layout inference, OCR
    and image extraction instead of each of them rendering the PDF again."""
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: True)
    rendered = ["page-1.png", "page-2.png"]
    render_calls = []
    received = {}
    saved_with = []

    def _render(*args, **kwargs):
        render_calls.append(kwargs)
        return rendered

    def _capture(name):
        def _inner(*args, **kwargs):
            received[name] = kwargs.get("image_paths")
            return MockDocumentLayout()

        return _inner

    _stub_page_render(monkeypatch, _render)
    monkeypatch.setattr(layout, model_target, _capture("model"))
    monkeypatch.setattr(pdfminer_processing, pdfminer_target, lambda *a, **k: ([], []))
    monkeypatch.setattr(
        pdfminer_processing,
        "merge_inferred_with_extracted_layout",
        lambda **k: MockDocumentLayout(),
    )
    monkeypatch.setattr(ocr, ocr_target, _capture("ocr"))
    monkeypatch.setattr(
        pdf_image_utils,
        "save_elements",
        lambda **kwargs: saved_with.append(kwargs["image_paths"]),
    )

    pdf._partition_pdf_or_image_local(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf") if file_arg is None else "",
        file=file_arg,
        extract_image_block_types=["Image", "Table"],
    )

    assert len(render_calls) == 1
    assert received == {"model": rendered, "ocr": rendered}
    assert saved_with == [rendered, rendered]


def test_partition_pdf_local_renders_streams_without_readinto(monkeypatch):
    """pdfium can only open streams that implement `readinto`, so a file-like is rendered from
    an on-disk copy and left rewound for the stages that read it next."""
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: True)

    class ReadSeekOnly:
        def __init__(self, data):
            self._buffer = io.BytesIO(data)

        def read(self, *args):
            return self._buffer.read(*args)

        def seek(self, *args):
            return self._buffer.seek(*args)

        def tell(self):
            return self._buffer.tell()

    rendered_inputs = []

    def _render(filename, file=None, *args, **kwargs):
        rendered_inputs.append((Path(filename).read_bytes(), file))
        return []

    _stub_page_render(monkeypatch, _render)
    monkeypatch.setattr(layout, "process_data_with_model", lambda *a, **k: MockDocumentLayout())
    monkeypatch.setattr(pdfminer_processing, "process_data_with_pdfminer", lambda *a, **k: ([], []))
    monkeypatch.setattr(
        pdfminer_processing,
        "merge_inferred_with_extracted_layout",
        lambda **k: MockDocumentLayout(),
    )
    monkeypatch.setattr(ocr, "process_data_with_ocr", lambda *a, **k: MockDocumentLayout())
    pdf_bytes = Path(example_doc_path("pdf/layout-parser-paper-fast.pdf")).read_bytes()
    stream = ReadSeekOnly(pdf_bytes)

    pdf._partition_pdf_or_image_local(filename="", file=stream)

    assert rendered_inputs == [(pdf_bytes, None)]
    assert stream.tell() == 0


def test_partition_pdf_local_does_not_prerender_when_inference_cannot_reuse_pages(monkeypatch):
    """Without inference support the pages would be rendered twice, so the pipeline keeps
    rendering per stage."""
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: False)
    _stub_page_render(monkeypatch, lambda *a, **k: pytest.fail("pdf must not be pre-rendered"))
    received = {}

    def _capture(name):
        def _inner(*args, **kwargs):
            received[name] = kwargs
            return MockDocumentLayout()

        return _inner

    monkeypatch.setattr(layout, "process_file_with_model", _capture("model"))
    monkeypatch.setattr(pdfminer_processing, "process_file_with_pdfminer", lambda *a, **k: ([], []))
    monkeypatch.setattr(
        pdfminer_processing,
        "merge_inferred_with_extracted_layout",
        lambda **k: MockDocumentLayout(),
    )
    monkeypatch.setattr(ocr, "process_file_with_ocr", _capture("ocr"))

    pdf._partition_pdf_or_image_local(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
    )

    assert received["model"].get("image_paths") is None
    assert received["ocr"].get("image_paths") is None


@pytest.mark.parametrize("file_mode", ["filename", "rb", "spool"])
@pytest.mark.parametrize(
    ("strategy", "starting_page_number", "expected_page_numbers", "origin"),
    # fast: can't capture the "intentionally left blank page" page
    # others: will ignore the actual blank page
    [
        (PartitionStrategy.FAST, 1, {1, 4}, {"pdfminer"}),
        (PartitionStrategy.FAST, 3, {3, 6}, {"pdfminer"}),
        (PartitionStrategy.HI_RES, 4, {4, 6, 7}, {"yolox", "pdfminer", "ocr_tesseract"}),
        (PartitionStrategy.OCR_ONLY, 1, {1, 3, 4}, {"ocr_tesseract"}),
    ],
)
def test_partition_pdf_outputs_valid_amount_of_elements_and_metadata_values(
    file_mode,
    strategy,
    starting_page_number,
    expected_page_numbers,
    origin,
):
    filename = example_doc_path("pdf/layout-parser-paper-with-empty-pages.pdf")

    # Test that the partition_pdf function can handle filename
    def _test(result):
        # validate that the result is a non-empty list of dicts
        assert len(result) > 10
        # check that the pdf has multiple different page numbers
        assert {element.metadata.page_number for element in result} == expected_page_numbers
        if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
            print(
                [
                    (element.metadata.detection_origin, element.category, element.text)
                    for element in result
                ]
            )
            assert {element.metadata.detection_origin for element in result} == origin

    if file_mode == "filename":
        result = pdf.partition_pdf(
            filename=filename, strategy=strategy, starting_page_number=starting_page_number
        )
        _test(result)
    elif file_mode == "rb":
        with open(filename, "rb") as f:
            result = pdf.partition_pdf(
                file=f, strategy=strategy, starting_page_number=starting_page_number
            )
            _test(result)
    else:
        with open(filename, "rb") as test_file:
            with SpooledTemporaryFile() as spooled_temp_file:
                spooled_temp_file.write(test_file.read())
                spooled_temp_file.seek(0)
                result = pdf.partition_pdf(
                    file=spooled_temp_file,
                    strategy=strategy,
                    starting_page_number=starting_page_number,
                )
                _test(result)


@pytest.fixture
def stub_model_name_test_ocr(monkeypatch):
    """Keep model selection independent of downstream OCR and page rendering."""

    def passthrough(source, out_layout, **kwargs):
        return out_layout

    monkeypatch.setattr(ocr, "process_file_with_ocr", passthrough)
    monkeypatch.setattr(ocr, "process_data_with_ocr", passthrough)
    _stub_page_render(monkeypatch, lambda *args, **kwargs: [])


@mock.patch.dict(os.environ, {"UNSTRUCTURED_HI_RES_MODEL_NAME": "checkbox"})
def test_partition_pdf_with_model_name_env_var(
    monkeypatch,
    stub_model_name_test_ocr,
):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)
        assert mock_process.call_args[1]["model_name"] == "checkbox"


def test_partition_pdf_passes_configured_dpi_to_inference(
    monkeypatch,
):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)
        assert mock_process.call_args[1]["pdf_image_dpi"] == 350


def test_partition_pdf_passes_render_max_pixels_to_inference(monkeypatch):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)

    with (
        mock.patch.object(
            layout,
            "process_file_with_model",
            return_value=MockDocumentLayout(),
        ) as mock_process,
        mock.patch.object(
            ocr,
            "process_file_with_ocr",
            return_value=MockDocumentLayout(),
        ),
    ):
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)

    assert mock_process.call_args[1]["pdf_render_max_pixels_per_page"] == 1_000_000_000

    with (
        open(filename, "rb") as file,
        mock.patch.object(
            layout,
            "process_data_with_model",
            return_value=MockDocumentLayout(),
        ) as mock_process,
        mock.patch.object(
            ocr,
            "process_data_with_ocr",
            return_value=MockDocumentLayout(),
        ),
    ):
        pdf.partition_pdf(file=file, strategy=PartitionStrategy.HI_RES)

    assert mock_process.call_args[1]["pdf_render_max_pixels_per_page"] == 1_000_000_000


def test_partition_pdf_render_too_large_error_is_unprocessable(monkeypatch):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        side_effect=pdf_image.PdfRenderTooLargeError(
            "PDF page would render to too many pixels for safe processing: "
            "page=1, pixels=1000000001, maximum=1000000000.",
        ),
    ):
        with pytest.raises(UnprocessableEntityError, match="too many pixels"):
            pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)


@pytest.mark.parametrize("model_name", ["checkbox", "yolox"])
def test_partition_pdf_with_model_name(
    monkeypatch,
    stub_model_name_test_ocr,
    model_name,
):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.HI_RES,
            model_name=model_name,
        )
        assert mock_process.call_args[1]["model_name"] == model_name

    with mock.patch.object(
        layout,
        "process_data_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        with open(filename, "rb") as f:
            pdf.partition_pdf(
                file=f,
                strategy=PartitionStrategy.HI_RES,
                model_name=model_name,
            )
            assert mock_process.call_args[1]["model_name"] == model_name


def test_partition_pdf_with_hi_res_model_name(monkeypatch, stub_model_name_test_ocr):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        pdf.partition_pdf(
            filename=filename, strategy=PartitionStrategy.HI_RES, hi_res_model_name="checkbox"
        )
        # unstructured-ingest uses `model_name` instead of `hi_res_model_name`
        assert mock_process.call_args[1]["model_name"] == "checkbox"


def test_partition_pdf_or_image_with_hi_res_model_name(monkeypatch, stub_model_name_test_ocr):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    monkeypatch.setattr(pdf, "pdf_has_extractable_text", lambda *args, **kwargs: False)
    with mock.patch.object(
        layout,
        "process_file_with_model",
        return_value=MockDocumentLayout(),
    ) as mock_process:
        pdf.partition_pdf_or_image(
            filename=filename, strategy=PartitionStrategy.HI_RES, hi_res_model_name="checkbox"
        )
        # unstructured-ingest uses `model_name` instead of `hi_res_model_name`
        assert mock_process.call_args[1]["model_name"] == "checkbox"


def test_partition_pdf_with_auto_strategy():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.AUTO)
    title = "LayoutParser: A Uniﬁed Toolkit for Deep Learning Based Document Image Analysis"
    assert elements[0].text == "arXiv:2103.15348v2 [cs.CV] 21 Jun 2021"
    assert elements[1].text == title
    assert elements[1].metadata.filename == "layout-parser-paper-fast.pdf"
    assert elements[1].metadata.file_directory == os.path.dirname(filename)


def test_partition_pdf_with_page_breaks():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None, include_page_breaks=True)
    assert "PageBreak" in [elem.category for elem in elements]


def test_partition_pdf_with_no_page_breaks():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None)
    assert "PageBreak" not in [elem.category for elem in elements]


def test_partition_pdf_with_fast_strategy():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(
        filename=filename, url=None, strategy=PartitionStrategy.FAST, starting_page_number=3
    )
    assert len(elements) > 10
    # check that the pdf has multiple different page numbers
    assert {element.metadata.page_number for element in elements} == {3, 4}
    for element in elements:
        assert element.metadata.filename == "layout-parser-paper-fast.pdf"


def _text_pdf(
    content: bytes,
    page_rotation: int = 0,
    font: bytes | None = None,
) -> bytes:
    """Create a one-page PDF with the supplied text operators."""
    writer = _writer_with_pages(b"BT /F1 12 Tf " + content + b" ET")
    page = writer.pages[0]
    page.rotate(page_rotation)
    if font is not None:
        page["/Resources"]["/Font"][NameObject("/F1")] = DictionaryObject.read_from_stream(
            io.BytesIO(font.lstrip()), pdf=None
        )
    return _pdf_bytes(writer)


def _shipping_label(matrix: str, page_rotation: int = 0) -> bytes:
    """Put a rotated order number between two ordinary lines."""
    return _text_pdf(
        f"70 700 Td (Shipping label) Tj {matrix} 80 250 Tm (PO-78650) Tj "
        "1 0 0 1 70 100 Tm (2026-12-25) Tj".encode(),
        page_rotation,
    )


@pytest.mark.parametrize("label_x", [96, 240], ids=["left", "right"])
@pytest.mark.parametrize(
    ("matrix", "label_y"),
    [("0 1 -1 0", 697), ("0 -1 1 0", 713)],
    ids=["up", "down"],
)
def test_fast_keeps_rotated_label_beside_list_item(label_x, matrix, label_y):
    data = _text_pdf(
        b"100 700 Td (- Alpha beta gamma delta) Tj "
        b"1 0 0 1 110 686 Tm (epsilon) Tj " + f"{matrix} {label_x} {label_y} Tm (AB) Tj".encode()
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert sorted(e.text for e in elements) == ["AB", "Alpha beta gamma delta epsilon"]


def test_fast_keeps_both_list_continuations_with_a_rotated_label_between_them():
    data = _text_pdf(
        b"100 700 Td (- Alpha beta gamma delta) Tj "
        b"1 0 0 1 220 686 Tm (epsilon) Tj "
        b"0 -1 1 0 150 685 Tm (AB) Tj "
        b"1 0 0 1 140 695 Tm /F1 8 Tf (zeta) Tj"
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["Alpha beta gamma delta epsilon zeta", "AB"]
    assert isinstance(elements[0], ListItem)
    assert elements[0].metadata.coordinates.points[2] == pytest.approx((258.016, 108.484))


@pytest.mark.parametrize("partitioner", [partition, pdf.partition_pdf])
@pytest.mark.parametrize("from_file", [False, True], ids=["filename", "file"])
@pytest.mark.parametrize("matrix", ["1 0 0 1", "0 1 -1 0", "0 -1 1 0", "-1 0 0 -1"])
def test_fast_rotated_order_number(tmp_path, partitioner, from_file, matrix):
    data = _shipping_label(matrix)
    path = tmp_path / "label.pdf"
    path.write_bytes(data)
    source = {"file": io.BytesIO(data)} if from_file else {"filename": str(path)}
    elements = partitioner(**source, strategy="fast")
    assert [e.text for e in elements] == ["Shipping label", "PO-78650", "2026-12-25"]


@pytest.mark.parametrize("label", ["CONFIDENTIAL", "DRAFT COPY"])
def test_fast_diagonal_watermark(label):
    # 52.3 degrees on a Letter page.
    data = _text_pdf(f"/F1 48 Tf .611527 .791224 -.791224 .611527 100 120 Tm ({label}) Tj".encode())
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [label]


@pytest.mark.parametrize(
    ("matrix", "rotation"),
    [("0 1 -1 0", 0), ("0 -1 1 0", 0), ("1 0 0 1", 270), ("1 0 0 1", 90)],
)
def test_fast_rotated_address(matrix, rotation):
    data = _text_pdf(
        f"{matrix} 250 400 Tm 14 TL (Ship to:) Tj T* (Jane Roe) Tj "
        "T* (12 Main Street) Tj T* (Springfield) Tj".encode(),
        rotation,
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["Ship to: Jane Roe 12 Main Street Springfield"]


@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0", "1 0 0 1"])
def test_fast_word_gaps(matrix):
    data = _text_pdf(f"{matrix} 250 400 Tm [(MNLI) -300 (Dev) -300 (Accuracy)] TJ".encode())
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["MNLI Dev Accuracy"]
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast", pdfminer_word_margin=0)
    assert [e.text for e in elements] == ["MNLIDevAccuracy"]


@pytest.mark.parametrize(
    ("rotation", "expected"),
    [
        (90, ["2026-12-25", "PO-78650", "Shipping label"]),
        (180, ["2026-12-25", "PO-78650", "Shipping label"]),
        (270, ["Shipping label", "PO-78650", "2026-12-25"]),
    ],
)
def test_fast_rotated_page(rotation, expected):
    data = _shipping_label("1 0 0 1", page_rotation=rotation)
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    # Separate boxes follow their position on the displayed page.
    assert [e.text for e in elements] == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("rotated-page-90.pdf", "Hello World"),
        ("pdf/layout-parser-paper.pdf", "arXiv:2103.15348v2"),
        ("pdf/multi-column-2p.pdf", "arXiv:2004.04906v3"),
    ],
)
def test_fast_rotated_text_in_sample(filename, expected):
    elements = pdf.partition_pdf(filename=example_doc_path(filename), strategy="fast")
    assert any(expected in e.text for e in elements)


def test_fast_respects_explicit_vertical_detection():
    data = _shipping_label("0 1 -1 0")
    config = PDFMinerConfig(detect_vertical=False)
    pages = pdf.extractable_elements(file=data, pdfminer_config=config)
    assert all(e.text != "PO-78650" for e in pages[0])
    assert config.detect_vertical is False


def _vertical_chinese_pdf(content: bytes, *, horizontal_font: bool = False) -> bytes:
    """Draw a Chinese column with Helvetica available for rotated text."""
    font = b"""
    << /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-V
       /DescendantFonts [<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light
           /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) >> >>] >>
    """
    if horizontal_font:
        font = font.replace(b"UniGB-UCS2-V", b"UniGB-UCS2-H")
    writer = _writer_with_pages(content)
    writer.pages[0]["/Resources"]["/Font"][NameObject("/CJK")] = DictionaryObject.read_from_stream(
        io.BytesIO(font.lstrip()), pdf=None
    )
    return _pdf_bytes(writer)


@pytest.mark.parametrize("mixed", [False, True])
def test_fast_preserves_native_vertical_chinese_column_order(mixed):
    content = b"BT /CJK 12 Tf 116 700 Td <7b2c4e005217> Tj -16 -22 Td <7b2c4e8c5217> Tj ET"
    if mixed:
        content += b" BT /F1 12 Tf 0 1 -1 0 80 250 Tm (PO-78650) Tj ET"
    elements = pdf.partition_pdf(file=io.BytesIO(_vertical_chinese_pdf(content)), strategy="fast")
    expected = ["PO-78650", "第 一 列第 二 列"] if mixed else ["第 一 列第 二 列"]
    assert [e.text for e in elements] == expected
    points = elements[-1].metadata.coordinates.points
    assert points[0] == pytest.approx((94, 90.56))
    assert points[2] == pytest.approx((122, 148.56))


def test_fast_keeps_rotated_digits_inside_native_vertical_column():
    """Keep the date in its column and group a separate rotated label on the same page."""
    data = _vertical_chinese_pdf(
        b"BT /CJK 12 Tf 100 700 Td <516c5143> Tj "
        b"/F1 12 Tf 0 -1 1 0 96.484 677.44 Tm (2024) Tj "
        b"/CJK 12 Tf 1 0 0 1 100 649.312 Tm <5e74590f> Tj ET "
        b"BT /F1 12 Tf 0 1 -1 0 80 250 Tm (PO-78650) Tj ET"
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["PO-78650", "公 元 2 0 2 4 年 夏"]
    points = elements[1].metadata.coordinates.points
    assert points[0] == pytest.approx((94, 90.56))
    assert points[2] == pytest.approx((106, 165.248))


@pytest.mark.parametrize(
    ("content", "horizontal_font", "expected", "top"),
    [
        pytest.param(
            b"BT /CJK 12 Tf 100 700 Td <516c5143> Tj 1 0 0 1 100 649.312 Tm <5e74590f> Tj\n"
            b"/F1 12 Tf 0 -1 1 0 96.484 677.44 Tm (2024) Tj ET",
            False,
            "公 元 2 0 2 4 年 夏",
            90.56,
            id="digits-drawn-last",
        ),
        pytest.param(
            b"BT /CJK 12 Tf 94 689.44 Td <516c> Tj 0 -12 Td <5143> Tj "
            b"/F1 12 Tf 0 -1 1 0 96.484 677.44 Tm (2024) Tj "
            b"/CJK 12 Tf 1 0 0 1 94 638.752 Tm <5e74> Tj 0 -12 Td <590f> Tj ET",
            True,
            "公 元 2 0 2 4 年 夏",
            90.56,
            id="horizontal-font",
        ),
        pytest.param(
            b"BT /F1 12 Tf 0 -1 1 0 96.484 677.44 Tm (2024) Tj "
            b"/CJK 12 Tf 1 0 0 1 100 649.312 Tm <5e74590f> Tj ET",
            False,
            "2 0 2 4 年 夏",
            114.56,
            id="digits-at-top",
        ),
    ],
)
def test_fast_keeps_rotated_digits_in_column(content, horizontal_font, expected, top):
    """Keep aligned digits with their column across font modes and drawing orders."""
    data = _vertical_chinese_pdf(content, horizontal_font=horizontal_font)
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [expected]
    points = elements[0].metadata.coordinates.points
    assert points[0] == pytest.approx((94, top))
    assert points[2] == pytest.approx((106, 165.248))


@pytest.mark.parametrize(
    ("content", "expected", "top", "bottom"),
    [
        pytest.param(
            b"BT /CJK 12 Tf 100 700 Td <4ee4548c> Tj "
            b"/F1 12 Tf 0 -1 1 0 96.484 677.44 Tm ( 6 ) Tj "
            b"/CJK 12 Tf 1 0 0 1 100 662.656 Tm <5e74> Tj "
            b"/F1 12 Tf 0 -1 1 0 96.484 652.096 Tm ( 12 ) Tj "
            b"/CJK 12 Tf 1 0 0 1 100 630.64 Tm <6708> Tj ET",
            "令 和 6 年 1 2 月",
            90.56,
            171.92,
            id="space-glyphs-around-digits",
        ),
        pytest.param(
            b"BT /CJK 12 Tf 100 671.872 Td <5e74> Tj 0 -25.344 Td <6708> Tj "
            b"/F1 12 Tf 0 -1 1 0 96.484 700 Tm (2024) Tj "
            b"0 -1 1 0 96.484 661.312 Tm (12) Tj "
            b"0 -1 1 0 96.484 635.968 Tm (25) Tj ET",
            "2 0 2 4 年 1 2 月 2 5",
            92,
            169.376,
            id="upright-characters-between-digit-runs",
        ),
    ],
)
def test_fast_keeps_rotated_digits_with_interior_column_neighbors(content, expected, top, bottom):
    """Keep dates in one column when the aligned digits are inside a rotated line."""
    data = _vertical_chinese_pdf(content)
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [expected]
    points = elements[0].metadata.coordinates.points
    assert points[0] == pytest.approx((94, top))
    assert points[2] == pytest.approx((106, bottom))


@pytest.mark.parametrize("matrix", ["0 1 -1 0 116 700", "0 -1 1 0 107 707"])
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("", "1 0 0 1 120 700 Tm ( to continue) Tj", "> to continue"),
        ("72 700 Td (Press ) Tj", "1 0 0 1 120 700 Tm ( to continue) Tj", "Press > to continue"),
        ("72 700 Td (Press ) Tj", "", "Press >"),
        (
            "72 714 Td (Follow the instructions.) Tj 0 -14 Td (Press ) Tj",
            "1 0 0 1 120 700 Tm ( to continue) Tj 1 0 0 1 72 686 Tm (and then wait.) Tj",
            "Follow the instructions. Press > to continue and then wait.",
        ),
    ],
    ids=["start", "middle", "end", "paragraph"],
)
def test_fast_keeps_single_rotated_glyph_in_horizontal_text(matrix, before, after, expected):
    """Keep an inline symbol with its sentence, including across line breaks."""
    data = _text_pdf(f"{before} {matrix} Tm (>) Tj {after}".encode())
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [expected]


def test_fast_keeps_rotated_label_separate_from_left_aligned_paragraph():
    """Keep aligned multi-character lines out of the vertical column check."""
    data = _text_pdf(
        b"94 680 Td (Here is a regular paragraph.) Tj 0 -1 1 0 96.484 677.44 Tm (PO-78650) Tj"
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["Here is a regular paragraph.", "PO-78650"]


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        pytest.param(
            b"1 0 0 1 100 685 Tm (0) Tj 28 0 Td (1) Tj -28 -15 Td (2) Tj 28 0 Td (3) Tj",
            ["Safety", "0 2", "Forklift", "1 3"],
            id="digits",
        ),
        pytest.param(b"1 0 0 1 100 685 Tm (X) Tj", ["Safety", "X", "Forklift"], id="x"),
        pytest.param(b"", ["Safety", "Forklift"], id="empty"),
    ],
)
def test_fast_keeps_upward_rotated_table_headings_in_order(cells, expected):
    """Read 11-point upward headings over single-character or empty table cells."""
    data = _text_pdf(
        b"/F1 11 Tf 0 1 -1 0 108.723 698 Tm (Safety) Tj 0 1 -1 0 136.723 698 Tm (Forklift) Tj "
        + cells
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == expected


def _form_pdf(content: bytes, depth: int, page_content: bytes = b"/Label Do") -> bytes:
    """Create a one-page PDF that draws the supplied text operators through nested forms."""
    writer = _writer_with_pages(page_content)
    page = writer.pages[0]
    resources = page["/Resources"]
    content = b"BT /F1 12 Tf " + content + b" ET"
    for _ in range(depth):
        form = _flate_stream(content)
        form[NameObject("/Subtype")] = NameObject("/Form")
        form[NameObject("/BBox")] = page.mediabox
        form[NameObject("/Resources")] = resources
        objects = DictionaryObject({NameObject("/Label"): writer._add_object(form)})
        resources = DictionaryObject({NameObject("/XObject"): objects})
        content = b"/Label Do"
    page[NameObject("/Resources")] = DictionaryObject({**page["/Resources"], **resources})
    return _pdf_bytes(writer)


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0", "1 0 0 1"])
def test_fast_text_in_form(depth, matrix):
    # A gap before an overprinted B, followed by a line outside the page.
    content = b"10 20 Td [(Order) -300 (B) 657 (Bill)] TJ 0 750 Td (Hidden) Tj"
    data = _form_pdf(content, depth, page_content=f"q {matrix} 80 250 cm /Label Do Q".encode())
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["Order Bill"]


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            b"72 700 Td (Either party may end this agreement with) Tj"
            b" 0 -14 Td (sixty days of written notice.) Tj"
            b" 0 -40 Td (Fees) Tj"
            b" 0 -40 Td (The customer pays 1,200 euros each month.) Tj",
            [
                "Either party may end this agreement with sixty days of written notice.",
                "Fees",
                "The customer pays 1,200 euros each month.",
            ],
            id="paragraphs",
        ),
        pytest.param(
            b"72 700 Td (Press ) Tj 0 1 -1 0 116 700 Tm (>) Tj"
            b" 1 0 0 1 120 700 Tm ( to continue) Tj",
            ["Press > to continue"],
            id="rotated-glyph",
        ),
        pytest.param(
            b"0 1 -1 0 80 600 Tm (Keep this side up) Tj 0 1 -1 0 94 600 Tm (and keep it dry) Tj",
            ["Keep this side up and keep it dry"],
            id="rotated-lines",
        ),
    ],
)
def test_fast_partitions_text_in_form_like_text_on_page(depth, content, expected):
    """A form, such as a page that was stamped onto another, holds lines and paragraphs too."""

    def partition(data: bytes):
        elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
        return [(type(e), e.text, e.metadata.coordinates.points) for e in elements]

    on_page = partition(_text_pdf(content))

    in_form = partition(_form_pdf(content, depth))

    assert [text for _, text, _ in in_form] == expected
    assert in_form == on_page


def test_fast_reads_columns_in_order_under_a_heading_in_a_form():
    """The heading's box must not cover the page, or the columns are read across."""
    left = [b"We measure our carbon", b"footprint every year and", b"publish the result."]
    right = [b"We buy clean energy for", b"every office and every", b"data center we run."]
    columns = b"BT /F1 12 Tf 20 TL 72 600 Td (%b) Tj T* (%b) Tj T* (%b) Tj" % tuple(left)
    columns += b" 260 46 Td (%b) Tj T* (%b) Tj T* (%b) Tj ET /Label Do" % tuple(right)
    heading = b"72 700 Td (Environmental Report) Tj"

    elements = pdf.partition_pdf(
        file=io.BytesIO(_form_pdf(heading, depth=1, page_content=columns)), strategy="fast"
    )

    text = " ".join(e.text for e in elements)
    assert text == b" ".join([b"Environmental Report", *left, *right]).decode()


@pytest.mark.parametrize("depth", [1, 2])
def test_fast_keeps_text_in_a_form_in_its_sentence(depth):
    sentence = (
        b"BT /F1 12 Tf 72 700 Td (The fee is ) Tj ET /Label Do BT 136 700 Td (% of sales.) Tj ET"
    )

    elements = pdf.partition_pdf(
        file=io.BytesIO(_form_pdf(b"129 700 Td (5) Tj", depth, page_content=sentence)),
        strategy="fast",
    )

    assert [e.text for e in elements] == ["The fee is 5% of sales."]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"70 700 Td <65e5672c8a9e> Tj", "日 本 語"),
        (
            b"100 700 Td <6625590f> Tj 6 -24 Td <3002300d> Tj -6 -24 Td <79cb51ac> Tj",
            "春 夏 。 」 秋 冬",
        ),
    ],
)
def test_fast_preserves_native_vertical_japanese_punctuation(content, expected):
    font = b"""
    << /Type /Font /Subtype /Type0 /BaseFont /HeiseiMin-W3 /Encoding /UniJIS-UCS2-V
       /DescendantFonts [<< /Type /Font /Subtype /CIDFontType0 /BaseFont /HeiseiMin-W3
           /CIDSystemInfo << /Registry (Adobe) /Ordering (Japan1) >> >>] >>
    """
    data = _text_pdf(content, font=font)
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [expected]


@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0"])
def test_fast_rotated_fake_bold(matrix):
    # Back up by just under each glyph's width to print it twice.
    data = _text_pdf(
        f"{matrix} 80 250 Tm [(B) 657 (B) (O) 768 (O) (L) 546 (L) (D) 712 (D)] TJ".encode()
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["BOLD"]


def test_fast_vertical_detection_is_per_page():
    stacked = _text_pdf(b"70 700 Td (A) Tj 0 -12 Td (B) Tj 0 -12 Td (C) Tj")
    writer = PdfWriter()
    writer.append(io.BytesIO(_shipping_label("0 1 -1 0")))
    writer.append(io.BytesIO(stacked))
    data = io.BytesIO()
    writer.write(data)
    elements = pdf.partition_pdf(file=data, strategy="fast")
    assert [e.text for e in elements if e.metadata.page_number == 1] == [
        "Shipping label",
        "PO-78650",
        "2026-12-25",
    ]
    second_page = [e.text for e in elements if e.metadata.page_number == 2]
    assert second_page == ["A B C"]


def test_fast_rotated_label_preserves_horizontal_lines_on_same_page():
    data = _text_pdf(
        b"70 700 Td (A) Tj 0 -12 Td (B) Tj 0 -12 Td (C) Tj 0 1 -1 0 80 250 Tm (PO-78650) Tj"
    )
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == ["A B C", "PO-78650"]


def test_fast_respects_custom_char_margin():
    data = _shipping_label("0 1 -1 0")
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast", pdfminer_char_margin=0)
    assert all(e.text != "PO-78650" for e in elements)


@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0"])
@pytest.mark.parametrize(("size", "label"), [(6, "Bill"), (3, "111")])
def test_fast_rotated_small_text_keeps_repeated_characters(matrix, size, label):
    data = _text_pdf(f"/F1 {size} Tf {matrix} 80 250 Tm ({label}) Tj".encode())
    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy="fast")
    assert [e.text for e in elements] == [label]


@pytest.mark.parametrize(
    ("matrix", "rect"),
    [("0 1 -1 0", (66, 710, 71, 723)), ("0 -1 1 0", (69, 677, 74, 690))],
)
def test_fast_rotated_link_after_repeated_characters(matrix, rect):
    data = _text_pdf(f"/F1 6 Tf {matrix} 70 700 Tm (Bill LINK) Tj".encode())
    writer = PdfWriter()
    writer.append(io.BytesIO(data))
    writer.add_annotation(0, Link(rect=rect, url="https://example.com"))
    stream = io.BytesIO()
    writer.write(stream)
    (element,) = pdf.partition_pdf(file=stream, strategy="fast")
    assert element.text == "Bill LINK"
    (link,) = element.metadata.links
    assert link["text"] == "LINK"
    assert link["start_index"] == element.text.index("LINK")


def test_partition_pdf_with_fast_neg_coordinates():
    filename = example_doc_path("pdf/negative-coords.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.FAST)
    assert len(elements) == 20
    # The form on this page starts off the page, but the text in it does not.
    assert all(x >= 0 and y >= 0 for e in elements for x, y in e.metadata.coordinates.points)


def test_partition_pdf_with_fast_groups_text():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.FAST)

    first_narrative_element = None
    for element in elements:
        if isinstance(element, NarrativeText):
            first_narrative_element = element
            break
    assert len(first_narrative_element.text) > 1000
    assert first_narrative_element.text.startswith("Abstract. Recent advances")
    assert first_narrative_element.text.endswith("https://layout-parser.github.io.")
    assert first_narrative_element.metadata.filename == "layout-parser-paper-fast.pdf"


def test_partition_pdf_with_fast_strategy_from_file():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    with open(filename, "rb") as f:
        elements = pdf.partition_pdf(file=f, url=None, strategy=PartitionStrategy.FAST)
    assert len(elements) > 10


def test_partition_pdf_with_fast_strategy_and_page_breaks(caplog):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        url=None,
        strategy=PartitionStrategy.FAST,
        include_page_breaks=True,
    )
    assert len(elements) > 10
    assert "PageBreak" in [elem.category for elem in elements]

    assert "unstructured_inference is not installed" not in caplog.text
    for element in elements:
        assert element.metadata.filename == "layout-parser-paper-fast.pdf"


def test_partition_pdf_with_fast_strategy_deduplicates_fake_bold(monkeypatch):
    """Test that fast strategy properly deduplicates fake-bold text in PDFs.

    Some PDFs create bold text by rendering each character twice at slightly offset
    positions (fake-bold). The fast strategy should remove these duplicate characters.
    """
    filename = example_doc_path("pdf/fake-bold-sample.pdf")

    # Extract WITHOUT deduplication (threshold=0) - shows doubled characters
    monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "0")
    reload(partition_config)
    elements_no_dedup = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)
    text_no_dedup = " ".join([el.text for el in elements_no_dedup])

    # Extract WITH deduplication (threshold=2.0) - shows clean text
    monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "2.0")
    reload(partition_config)
    elements_with_dedup = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)
    text_with_dedup = " ".join([el.text for el in elements_with_dedup])

    # Verify fake-bold text shows doubled characters without deduplication
    assert "BBOOLLDD" in text_no_dedup, (
        "Without deduplication, fake-bold text should show doubled chars like 'BBOOLLDD'"
    )

    # Verify deduplication produces clean text
    assert "BOLD" in text_with_dedup, "With deduplication, text should contain clean 'BOLD'"

    # Verify deduplicated text is shorter
    assert len(text_with_dedup) < len(text_no_dedup), (
        f"Deduplicated text ({len(text_with_dedup)} chars) should be shorter "
        f"than non-deduplicated text ({len(text_no_dedup)} chars)"
    )


def test_partition_pdf_with_fast_strategy_extracts_embedded_cmap_text():
    """Test that fast strategy extracts text from CIDFonts with embedded CMap streams.

    Some PDF generators (e.g. Prince XML) embed custom Encoding CMaps as PDF streams
    rather than using predefined CMap names. Without handling this, pdfminer.six silently
    falls back to an empty CMap and all text using those fonts is lost.

    The test fixture has two fonts: a simple Type1 font (Helvetica) that pdfminer handles
    fine, and a Type0/CIDFont with an embedded CMap named "Test-Identity-H" that triggers
    the bug.
    """
    filename = example_doc_path("pdf/embedded-cmap-cidfont.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.FAST)

    all_text = " ".join(e.text for e in elements)

    # The Helvetica heading should always be extracted
    assert "Heading in Helvetica" in all_text

    # These strings are rendered with the CIDFont using the embedded CMap.
    # Without the fix, they would be silently dropped.
    assert "This text uses an embedded CMap" in all_text
    assert "and should be extractable" in all_text

    assert len(elements) == 3


def test_partition_pdf_with_hi_res_strategy_extracts_embedded_cmap_text():
    """Same as the fast strategy test but through hi_res, since both strategies use pdfminer."""
    filename = example_doc_path("pdf/embedded-cmap-cidfont.pdf")
    elements = pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.HI_RES)

    all_text = " ".join(e.text for e in elements)

    assert "This text uses an embedded CMap" in all_text
    assert "and should be extractable" in all_text


def test_partition_pdf_raises_with_bad_strategy():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    with pytest.raises(ValueError):
        pdf.partition_pdf(filename=filename, url=None, strategy="made_up")


def test_partition_pdf_falls_back_to_fast(monkeypatch, caplog):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")

    def mock_exists(dep):
        return dep not in ["unstructured_inference", "unstructured_pytesseract"]

    monkeypatch.setattr(strategies, "dependency_exists", mock_exists)

    mock_return = [[Text("Hello there!")], []]
    with mock.patch.object(
        pdf,
        "extractable_elements",
        return_value=mock_return,
    ) as mock_partition:
        pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.HI_RES)

    mock_partition.assert_called_once()
    assert "unstructured_inference is not installed" in caplog.text


def test_partition_pdf_falls_back_to_fast_from_ocr_only(monkeypatch, caplog):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")

    def mock_exists(dep):
        return dep not in ["unstructured_pytesseract"]

    monkeypatch.setattr(strategies, "dependency_exists", mock_exists)

    mock_return = [[Text("Hello there!")], []]
    with (
        mock.patch.object(
            pdf,
            "extractable_elements",
            return_value=mock_return,
        ) as mock_partition,
        mock.patch.object(
            pdf,
            "_partition_pdf_or_image_with_ocr",
        ) as mock_partition_ocr,
    ):
        pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.OCR_ONLY)

    mock_partition.assert_called_once()
    mock_partition_ocr.assert_not_called()
    assert "pytesseract is not installed" in caplog.text


@pytest.mark.parametrize("strategy", [PartitionStrategy.OCR_ONLY, PartitionStrategy.AUTO])
def test_scanned_pdf_rejects_missing_configured_ocr_before_hi_res(monkeypatch, mocker, strategy):
    monkeypatch.setenv("OCR_AGENT", OCR_AGENT_PADDLE)
    monkeypatch.setattr(strategies, "dependency_exists", lambda dep: dep != "paddle")
    mocker.patch.object(pdf, "extractable_elements", return_value=[])
    local = mocker.patch.object(pdf, "_partition_pdf_or_image_local", side_effect=AssertionError)
    infer = mocker.patch.object(layout, "process_file_with_model", side_effect=AssertionError)

    with pytest.raises(ValueError, match="OCRAgentPaddle"):
        pdf.partition_pdf(filename=example_doc_path("pdf/loremipsum-flat.pdf"), strategy=strategy)

    local.assert_not_called()
    infer.assert_not_called()


@pytest.mark.parametrize("role", ["page", "table"])
def test_hi_res_rejects_missing_ocr_before_rendering(monkeypatch, mocker, role):
    monkeypatch.setattr(
        strategies, "dependency_exists", lambda dep: dep != "unstructured_paddleocr"
    )
    mocker.patch.object(pdf, "pdf_has_extractable_text", return_value=False)
    mocker.patch.object(pdf, "_inference_reuses_page_images", return_value=True)
    render = mocker.patch.object(
        pdf_image_utils, "convert_pdf_to_image", side_effect=AssertionError
    )
    infer = mocker.patch.object(layout, "process_file_with_model", side_effect=AssertionError)

    with pytest.raises(ValueError, match=rf"{role}.*OCRAgentPaddle"):
        pdf.partition_pdf(
            filename=example_doc_path("pdf/loremipsum-flat.pdf"),
            strategy=PartitionStrategy.HI_RES,
            ocr_agent=OCR_AGENT_PADDLE if role == "page" else OCR_AGENT_TESSERACT,
            infer_table_structure=role == "table",
            table_ocr_agent=OCR_AGENT_PADDLE,
        )

    render.assert_not_called()
    infer.assert_not_called()


def test_partition_pdf_falls_back_to_ocr_only(monkeypatch, caplog):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")

    def mock_exists(dep):
        return dep not in ["unstructured_inference"]

    monkeypatch.setattr(strategies, "dependency_exists", mock_exists)

    mock_return = [Text("Hello there!")]
    with mock.patch.object(
        pdf,
        "_partition_pdf_or_image_with_ocr",
        return_value=mock_return,
    ) as mock_partition:
        pdf.partition_pdf(filename=filename, url=None, strategy=PartitionStrategy.HI_RES)

    mock_partition.assert_called_once()
    assert "unstructured_inference is not installed" in caplog.text


@pytest.mark.parametrize("strategy", [PartitionStrategy.OCR_ONLY, PartitionStrategy.HI_RES])
def test_ocr_only_uses_explicit_agent_even_on_fallback(monkeypatch, mocker, strategy):
    monkeypatch.setenv("OCR_AGENT", OCR_AGENT_TESSERACT)
    monkeypatch.setattr(
        strategies, "dependency_exists", lambda dep: dep in {"paddle", "unstructured_paddleocr"}
    )
    get_instance = mocker.patch.object(pdf.OCRAgent, "get_instance")
    get_instance.return_value.get_layout_elements_from_image.return_value.as_list.return_value = []
    mocker.patch.object(
        pdf_image_utils, "convert_pdf_to_images", return_value=iter([Image.new("RGB", (10, 10))])
    )

    pdf.partition_pdf(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        strategy=strategy,
        ocr_agent=OCR_AGENT_PADDLE,
        languages=["eng"],
    )

    get_instance.assert_called_once_with(ocr_agent_module=OCR_AGENT_PADDLE, language="en")


def test_partition_pdf_uses_table_extraction():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    with mock.patch(
        "unstructured.partition.pdf_image.ocr.process_file_with_ocr",
    ) as mock_process_file_with_model:
        pdf.partition_pdf(filename, infer_table_structure=True)
        assert mock_process_file_with_model.call_args[1]["infer_table_structure"]


@pytest.mark.parametrize(
    "ocr_mode",
    [
        "entire_page",
        "individual_blocks",
    ],
)
def test_partition_pdf_hi_table_extraction_with_languages(ocr_mode):
    filename = example_doc_path("pdf/korean-text-with-tables.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        ocr_mode=ocr_mode,
        languages=["kor"],
        strategy=PartitionStrategy.HI_RES,
        infer_table_structure=True,
        pdf_image_dpi=200,
    )
    table = [el.metadata.text_as_html for el in elements if el.metadata.text_as_html]
    assert elements[0].metadata.languages == ["kor"]
    assert len(table) == 2
    assert "<table><thead><tr>" in table[0]
    assert "</thead><tbody><tr>" in table[0]
    # FIXME(yuming): didn't test full sentence here since unit test and docker test have
    # some differences on spaces between characters
    assert "업" in table[0]


@pytest.mark.parametrize(
    "strategy",
    [
        PartitionStrategy.FAST,
        PartitionStrategy.HI_RES,
        PartitionStrategy.OCR_ONLY,
    ],
)
def test_partition_pdf_strategies_keep_languages_metadata(strategy):
    filename = example_doc_path("pdf/korean-text-with-tables.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        languages=["kor"],
        strategy=strategy,
    )
    assert elements[0].metadata.languages == ["kor"]


@pytest.mark.parametrize(
    "strategy",
    [
        PartitionStrategy.FAST,
        PartitionStrategy.HI_RES,
        PartitionStrategy.OCR_ONLY,
    ],
)
def test_partition_pdf_detects_document_language(strategy):
    filename = pdf_language_doc_path(strategy)
    elements = pdf.partition_pdf(
        filename=filename,
        url=None,
        strategy=strategy,
    )

    assert len(elements) > 0
    assert elements[0].metadata.languages == ["fra"]
    assert elements[-1].metadata.languages == ["fra"]


@pytest.mark.parametrize(
    "strategy",
    [
        PartitionStrategy.FAST,
        PartitionStrategy.HI_RES,
        PartitionStrategy.OCR_ONLY,
    ],
)
def test_partition_pdf_detects_language_per_element(strategy):
    filename = pdf_language_doc_path(strategy)
    elements = pdf.partition_pdf(
        filename=filename,
        url=None,
        strategy=strategy,
        detect_language_per_element=True,
    )

    assert len(elements) > 0
    assert elements[0].metadata.languages == ["fra"]
    assert elements[-1].metadata.languages == ["eng"]


@pytest.mark.parametrize(
    "ocr_mode",
    [
        "entire_page",
        "individual_blocks",
    ],
)
def test_partition_pdf_hi_res_ocr_mode_with_table_extraction(ocr_mode):
    # Fixture pages 1, 2, and 3 contain original paper pages 5, 6, and 8.
    original_pages = dict(enumerate((5, 6, 8), start=1))
    filename = example_doc_path("pdf/layout-parser-paper-tables.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        ocr_mode=ocr_mode,
        strategy=PartitionStrategy.HI_RES,
        infer_table_structure=True,
    )
    assert {el.metadata.page_number for el in elements} == set(original_pages)
    tables = [el for el in elements if el.category == ElementType.TABLE]
    assert [original_pages[el.metadata.page_number] for el in tables] == [5, 8]
    table = [el.metadata.text_as_html for el in tables]
    assert all(table)
    assert len([el for el in elements if el.metadata.text_as_html]) == 2
    assert "<table><thead><tr>" in table[0]
    assert "</thead><tbody><tr>" in table[0]
    assert "Layouts of history Japanese documents" in table[0]
    assert "Layouts of scanned modern magazines and scientific report" in table[0]
    assert "Layouts of scanned US newspapers from the 20th century" in table[0]


def test_partition_pdf_with_copy_protection():
    filename = example_doc_path("pdf/copy-protected.pdf")
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)
    title = "LayoutParser: A Uniﬁed Toolkit for Deep Learning Based Document Image Analysis"
    title_elements = [e for e in elements if e.text == title]
    assert len(title_elements) > 0, f"Expected to find title '{title}' in elements"
    assert {element.metadata.page_number for element in elements} == {1, 2}
    assert title_elements[0].metadata.detection_class_prob is not None
    assert isinstance(title_elements[0].metadata.detection_class_prob, float)


def test_partition_pdf_with_dpi():
    filename = example_doc_path("pdf/copy-protected.pdf")
    with mock.patch.object(
        layout, "process_file_with_model", return_value=MockDocumentLayout()
    ) as mock_process:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES, pdf_image_dpi=100)
        assert mock_process.call_args[1]["pdf_image_dpi"] == 100


def test_partition_pdf_requiring_recursive_text_grab():
    filename = example_doc_path("pdf/reliance.pdf")
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)
    assert elements[0].metadata.page_number == 1
    assert elements[-1].metadata.page_number == 3

    # -- Pages 2 and 3 are the halves of one spread. Each draws the whole spread through form
    # -- objects, with the other half's text off the page, so each text belongs to one page only.
    def pages_with(text):
        return [el.metadata.page_number for el in elements if text in el.text]

    assert pages_with("India’s largest company") == [2]
    assert pages_with("Key Performance Indicators") == [3]


def test_partition_pdf_text_not_extractable():
    filename = example_doc_path("pdf/loremipsum-flat.pdf")
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)
    assert len(elements) == 0


def test_partition_pdf_fails_if_pdf_not_processable(monkeypatch):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")

    def mock_exists(dep):
        return dep not in ["unstructured_inference", "unstructured_pytesseract"]

    monkeypatch.setattr(strategies, "dependency_exists", mock_exists)
    monkeypatch.setattr(pdf, "extractable_elements", lambda *args, **kwargs: [])

    with pytest.raises(ValueError):
        pdf.partition_pdf(filename=filename)


def test_partition_pdf_fast_groups_text_in_text_box():
    filename = example_doc_path("pdf/chevron-page.pdf")
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)
    expected_coordinate_points_0 = (
        (193.1741, 71.94000000000005),
        (193.1741, 91.94000000000005),
        (418.6881, 91.94000000000005),
        (418.6881, 71.94000000000005),
    )
    expected_coordinate_system_0 = PixelSpace(width=612, height=792)
    expected_elem_metadata_0 = ElementMetadata(
        coordinates=CoordinatesMetadata(
            points=expected_coordinate_points_0,
            system=expected_coordinate_system_0,
        ),
    )
    assert elements[0] == Title(
        "eastern mediterranean",
        metadata=expected_elem_metadata_0,
    )
    assert isinstance(elements[1], NarrativeText)
    assert str(elements[1]).startswith("We")
    assert str(elements[1]).endswith("Jordan and Egypt.")

    expected_coordinate_points_3 = (
        (95.6683, 181.16470000000004),
        (95.6683, 226.16470000000004),
        (166.7908, 226.16470000000004),
        (166.7908, 181.16470000000004),
    )
    expected_coordinate_system_3 = PixelSpace(width=612, height=792)
    expected_elem_metadata_3 = ElementMetadata(
        coordinates=CoordinatesMetadata(
            points=expected_coordinate_points_3,
            system=expected_coordinate_system_3,
        ),
    )
    assert elements[2] == Text("2.5", metadata=expected_elem_metadata_3)


def test_partition_pdf_with_metadata_filename():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        url=None,
        include_page_breaks=True,
        metadata_filename="test",
    )
    for element in elements:
        assert element.metadata.filename == "test"


def test_partition_pdf_with_fast_strategy_from_file_with_metadata_filename():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    with open(filename, "rb") as f:
        elements = pdf.partition_pdf(
            file=f,
            url=None,
            strategy=PartitionStrategy.FAST,
            metadata_filename="test",
        )
    for element in elements:
        assert element.metadata.filename == "test"


@pytest.mark.parametrize("file_mode", ["filename", "rb", "spool"])
@pytest.mark.parametrize(
    "strategy",
    [
        PartitionStrategy.AUTO,
        PartitionStrategy.HI_RES,
        PartitionStrategy.FAST,
        PartitionStrategy.OCR_ONLY,
    ],
)
@pytest.mark.parametrize("metadata_last_modified", [None, "2020-07-05T09:24:28"])
def test_partition_pdf_metadata_date(
    mocker: MockFixture,
    file_mode: str,
    strategy: str,
    metadata_last_modified: str | None,
):
    filename = example_doc_path("pdf/copy-protected.pdf")
    filesystem_last_modified = "2029-07-05T09:24:28"
    expected_last_modified = (
        metadata_last_modified if metadata_last_modified else filesystem_last_modified
    )
    if not metadata_last_modified and file_mode != "filename":
        expected_last_modified = None

    mocker.patch(
        "unstructured.partition.pdf.get_last_modified_date",
        return_value=filesystem_last_modified,
    )

    if file_mode == "filename":
        elements = pdf.partition_pdf(
            filename=filename,
            strategy=strategy,
            metadata_last_modified=metadata_last_modified,
        )
    elif file_mode == "rb":
        with open(filename, "rb") as f:
            elements = pdf.partition_pdf(
                file=f,
                strategy=strategy,
                metadata_last_modified=metadata_last_modified,
            )
    else:
        with open(filename, "rb") as test_file:
            with SpooledTemporaryFile() as spooled_temp_file:
                spooled_temp_file.write(test_file.read())
                spooled_temp_file.seek(0)
                elements = pdf.partition_pdf(
                    file=spooled_temp_file,
                    strategy=strategy,
                    metadata_last_modified=metadata_last_modified,
                )

    assert {el.metadata.last_modified for el in elements} == {expected_last_modified}


@pytest.mark.parametrize("strategy", [PartitionStrategy.FAST, PartitionStrategy.HI_RES])
def test_partition_pdf_with_json(strategy: str):
    elements = pdf.partition_pdf(
        example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        strategy=strategy,
    )
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_by_title_on_partition_pdf():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    elements = pdf.partition_pdf(filename=filename)
    chunk_elements = pdf.partition_pdf(filename, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)
    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_pdf_formats_languages_for_tesseract():
    filename = example_doc_path("pdf/DA-1p.pdf")
    with mock.patch.object(ocr, "process_file_with_ocr", mock.MagicMock()) as mock_process:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES, languages=["en"])
        assert mock_process.call_args[1]["ocr_languages"] == "eng"


def test_partition_pdf_warns_with_ocr_languages(caplog):
    filename = example_doc_path("pdf/chevron-page.pdf")
    pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES, ocr_languages="eng")
    assert "The ocr_languages kwarg will be deprecated" in caplog.text


def test_partition_categorization_backup():
    text = "This is Clearly a Title"
    with mock.patch.object(pdf, "_partition_pdf_or_image_local", return_value=[Text(text)]):
        elements = pdf.partition_pdf_or_image(
            example_doc_path("pdf/layout-parser-paper-fast.pdf"),
            strategy=PartitionStrategy.HI_RES,
        )
        # Should NOT have changed the element class from Text to Title
        assert isinstance(elements[0], Text)
        assert elements[0].text == text


@pytest.mark.parametrize(
    "filename",
    [example_doc_path("pdf/layout-parser-paper-fast.pdf")],
)
def test_combine_numbered_list(filename):
    elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.AUTO)
    first_list_element = None
    for element in elements:
        if isinstance(element, ListItem):
            first_list_element = element
            break
    assert len(elements) < 28
    assert len([element for element in elements if isinstance(element, ListItem)]) == 4
    assert first_list_element.text.endswith(
        "character recognition, and other DIA tasks (Section 3)",
    )


@pytest.mark.parametrize(
    ("filename", "strategy"),
    [
        (example_doc_path("pdf/layout-parser-paper-fast.pdf"), "fast"),
        (example_doc_path("pdf/layout-parser-paper-fast.pdf"), "hi_res"),
    ],
)
def test_partition_pdf_hyperlinks(filename, strategy):
    elements = pdf.partition_pdf(filename=filename, strategy=strategy)
    links = [
        {
            "text": "8",
            "url": "cite.gardner2018allennlp",
            "start_index": 138,
        },
        {
            "text": "34",
            "url": "cite.wolf2019huggingface",
            "start_index": 141,
        },
        {
            "text": "35",
            "url": "cite.wu2019detectron2",
            "start_index": 168,
        },
    ]
    assert elements[-1].metadata.links == links


@pytest.mark.parametrize(
    ("filename", "strategy"),
    [
        (example_doc_path("pdf/embedded-link.pdf"), "fast"),
        (example_doc_path("pdf/embedded-link.pdf"), "hi_res"),
    ],
)
def test_partition_pdf_hyperlinks_multiple_lines(filename, strategy):
    elements = pdf.partition_pdf(filename=filename, strategy=strategy)
    assert elements[-1].metadata.links[-1]["text"] == "capturing"
    assert len(elements[-1].metadata.links) == 2


def test_partition_pdf_uses_model_name():
    with mock.patch.object(
        pdf,
        "_partition_pdf_or_image_local",
    ) as mockpartition:
        pdf.partition_pdf(
            example_doc_path("pdf/layout-parser-paper-fast.pdf"),
            model_name="test",
            strategy=PartitionStrategy.HI_RES,
        )

        mockpartition.assert_called_once()
        assert "model_name" in mockpartition.call_args.kwargs
        assert mockpartition.call_args.kwargs["model_name"]


def test_partition_pdf_uses_hi_res_model_name():
    with mock.patch.object(
        pdf,
        "_partition_pdf_or_image_local",
    ) as mockpartition:
        pdf.partition_pdf(
            example_doc_path("pdf/layout-parser-paper-fast.pdf"),
            hi_res_model_name="test",
            strategy=PartitionStrategy.HI_RES,
        )

        mockpartition.assert_called_once()
        assert "hi_res_model_name" in mockpartition.call_args.kwargs
        assert mockpartition.call_args.kwargs["hi_res_model_name"]


def test_partition_pdf_word_bbox_not_char():
    filename = example_doc_path("pdf/interface-config-guide-p93.pdf")
    try:
        elements = pdf.partition_pdf(filename=filename, strategy="fast")
    except Exception as e:
        raise ("Partitioning fail: %s" % e)
    assert len(elements) == 17


def test_partition_pdf_fast_no_mapping_errors():
    filename = example_doc_path("pdf/a1977-backus-p21.pdf")
    """Verify there is no regression for https://github.com/Unstructured-IO/unstructured/pull/2940,
    failing to map old parent_id's to new"""
    pdf.partition_pdf(filename=filename, strategy="fast")


def test_partition_pdf_raises_TypeError_for_invalid_languages():
    filename = example_doc_path("pdf/chevron-page.pdf")
    with pytest.raises(TypeError):
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES, languages="eng")


@pytest.mark.parametrize(
    ("threshold", "expected"),
    [
        (0.4, [True, False, False, False, False]),
        (0.1, [True, True, False, False, False]),
    ],
)
def test_check_annotations_within_element(threshold, expected):
    annotations = [
        {"bbox": [0, 0, 1, 1], "page_number": 1},
        {"bbox": [0, 0, 3, 1], "page_number": 1},
        {"bbox": [0, 0, 1, 1], "page_number": 2},
        {"bbox": [0, 0, 0, 1], "page_number": 1},
        {"bbox": [3, 0, 4, 1], "page_number": 1},
    ]
    element_bbox = (0, 0, 1, 1)
    filtered = pdf.check_annotations_within_element(annotations, element_bbox, 1, threshold)
    results = [annotation in filtered for annotation in annotations]
    assert results == expected


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (None, "yolox"),
        ("test", "test"),
    ],
)
def test_default_hi_res_model(env, expected, monkeypatch):
    if env is not None:
        monkeypatch.setenv("UNSTRUCTURED_HI_RES_MODEL_NAME", env)
    assert pdf.default_hi_res_model() == expected


def test_partition_model_name_default_to_None():
    filename = example_doc_path("pdf/DA-1p.pdf")
    try:
        pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.HI_RES,
            ocr_languages="eng",
            model_name=None,
        )
    except AttributeError:
        pytest.fail("partition_pdf() raised AttributeError unexpectedly!")


def test_partition_hi_res_model_name_default_to_None():
    filename = example_doc_path("pdf/DA-1p.pdf")
    try:
        pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.HI_RES,
            hi_res_model_name=None,
        )
    except AttributeError:
        pytest.fail("partition_pdf() raised AttributeError unexpectedly!")


@pytest.mark.parametrize(
    ("strategy", "ocr_func"),
    [
        (
            PartitionStrategy.HI_RES,
            "unstructured_pytesseract.image_to_pdf_or_hocr",
        ),
        (
            PartitionStrategy.OCR_ONLY,
            "unstructured_pytesseract.image_to_pdf_or_hocr",
        ),
        (
            PartitionStrategy.OCR_ONLY,
            "unstructured_pytesseract.image_to_string",
        ),
    ],
)
def test_ocr_language_passes_through(strategy, ocr_func):
    # Create an exception that will be raised directly after OCR is called to stop execution
    class CallException(Exception):
        pass

    mock_ocr_func = mock.Mock(side_effect=CallException("Function called!"))
    # Patch the ocr function with the mock that will record the call and then terminate
    with mock.patch(ocr_func, mock_ocr_func), pytest.raises(CallException):
        pdf.partition_pdf(
            example_doc_path("pdf/layout-parser-paper-fast.pdf"),
            strategy=strategy,
            ocr_languages="kor",
        )
    # Check that the language parameter was passed down as expected
    kwargs = mock_ocr_func.call_args.kwargs
    assert "lang" in kwargs
    assert kwargs["lang"] == "kor"


@pytest.mark.parametrize(
    ("annots", "height", "coordinate_system", "page_number", "expected"),
    [
        (["BS", "BE"], 300, PixelSpace(300, 300), 1, 0),
        (
            [
                {
                    "Type": "/'Annot'",
                    "Subtype": "/'Link'",
                    "A": {
                        "Type": "/'Action'",
                        "S": "/'URI'",
                        "URI": "b'https://layout-parser.github.io'",
                    },
                    "BS": {"S": "/'S'", "W": 1},
                    "Border": [0, 0, 1],
                    "C": [0, 1, 1],
                    "H": "/'I'",
                    "Rect": [304.055, 224.156, 452.472, 234.368],
                },
                {
                    "Type": "/'Annot'",
                    "Subtype": "/'Link'",
                    "A": {"S": "/'GoTo'", "D": "b'cite.harley2015evaluation'"},
                    "BS": {"S": "/'S'", "W": 1},
                    "Border": [0, 0, 1],
                    "C": [0, 1, 0],
                    "H": "/'I'",
                    "Rect": (468.305, 128.081, 480.26, 136.494),
                },
            ],
            792,
            PixelSpace(612, 792),
            1,
            2,
        ),
        (
            [
                {
                    "Type": "/'Annot'",
                    "Subtype": "/'Link'",
                    "A": {
                        "Type": "/'Action'",
                        "S": "/'URI'",
                        "URI": "b'https://layout-parser.github.io'",
                    },
                    "BS": {"S": "/'S'", "W": 1},
                    "Border": [0, 0, 1],
                    "C": [0, 1, 1],
                    "H": "/'I'",
                    "Rect": "I am not a tuple or list!",
                },
                {
                    "Type": "/'Annot'",
                    "Subtype": "/'Link'",
                    "A": {"S": "/'GoTo'", "D": "b'cite.harley2015evaluation'"},
                    "BS": {"S": "/'S'", "W": 1},
                    "Border": [0, 0, 1],
                    "C": [0, 1, 0],
                    "H": "/'I'",
                    "Rect": (468.305, 128.081, 480.26),
                },
            ],
            792,
            PixelSpace(612, 792),
            1,
            0,
        ),
    ],
)
def test_get_uris_from_annots_string_annotation(
    annots, height, coordinate_system, page_number, expected
):
    annotation_list = get_uris_from_annots(annots, height, coordinate_system, page_number)
    assert len(annotation_list) == expected


@pytest.mark.parametrize("file_mode", ["filename", "rb", "spool"])
@pytest.mark.parametrize(
    ("filename", "is_image"),
    [
        (example_doc_path("pdf/layout-parser-paper-fast.pdf"), False),
        (example_doc_path("img/layout-parser-paper-fast.jpg"), True),
    ],
)
def test_partition_pdf_with_ocr_only_strategy(
    file_mode,
    filename,
    is_image,
):
    if file_mode == "filename":
        elements = pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.OCR_ONLY,
            languages=["eng"],
            is_image=is_image,
        )
    elif file_mode == "rb":
        with open(filename, "rb") as f:
            elements = pdf.partition_pdf(
                file=f,
                strategy=PartitionStrategy.OCR_ONLY,
                languages=["eng"],
                is_image=is_image,
            )
    else:
        with open(filename, "rb") as test_file:
            with SpooledTemporaryFile() as spooled_temp_file:
                spooled_temp_file.write(test_file.read())
                spooled_temp_file.seek(0)
                elements = pdf.partition_pdf(
                    file=spooled_temp_file,
                    strategy=PartitionStrategy.OCR_ONLY,
                    languages=["eng"],
                    is_image=is_image,
                )

    assert elements[0].metadata.languages == ["eng"]
    # check pages
    if is_image:
        assert {el.metadata.page_number for el in elements} == {1}
    else:
        assert {el.metadata.page_number for el in elements} == {1, 2}

    # check coordinates
    for element in elements:
        if element.metadata.coordinates:
            for point in element.metadata.coordinates.points:
                if point[0] and point[1]:
                    assert point[0] is not math.nan
                    assert point[1] is not math.nan

    # check detection origin
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"ocr_tesseract"}


def test_partition_pdf_with_all_number_table_and_ocr_only_strategy():
    # AttributeError was previously being raised when partitioning documents that contained only
    # numerical values with `strategy=PartitionStrategy.OCR_ONLY`
    filename = example_doc_path("pdf/all-number-table.pdf")
    assert pdf.partition_pdf(filename, strategy=PartitionStrategy.OCR_ONLY)


def _pdf_with_table_columns_as_text_blocks(rows: list[list[str]]) -> bytes:
    """One-page PDF with a ruled table whose lines are so close that pdfminer reads each column
    as one text block."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    fonts = DictionaryObject(
        {
            NameObject(name): DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject(base_font),
                }
            )
            for name, base_font in (("/F1", "/Helvetica"), ("/F2", "/Helvetica-Bold"))
        }
    )
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})

    def text(font: str, size: int, x: int, y: int, value: str) -> str:
        return f"BT /{font} {size} Tf {x} {y} Td ({value}) Tj ET"

    bottom = 579 - 13 * (len(rows) - 1) - 8
    content = [
        text("F2", 16, 80, 700, "Annual Sales by Region"),
        text("F1", 11, 80, 670, "The table below lists unit sales for each region by year."),
        *(
            text("F1" if r else "F2", 11, x, 579 - 13 * r, cell)
            for r, row in enumerate(rows)
            for x, cell in zip((90, 260, 380, 500), row)
        ),
        *(f"80 {y} m 560 {y} l S" for y in (600, 575, bottom)),
        *(f"{x} 600 m {x} {bottom} l S" for x in (80, 560)),
        text("F1", 11, 80, bottom - 30, "Figures are in thousands of units."),
    ]
    stream = DecodedStreamObject()
    stream.set_data("\n".join(content).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_partition_pdf_hi_res_reads_table_text_by_rows():
    rows = [
        ["Region", "2021", "2022", "2023"],
        ["North", "1,204", "1,350", "1,512"],
        ["South", "980", "1,045", "1,110"],
        ["East", "1,530", "1,610", "1,705"],
        ["West", "870", "925", "990"],
        ["Total", "4,584", "4,930", "5,317"],
    ]

    elements = pdf.partition_pdf(
        file=io.BytesIO(_pdf_with_table_columns_as_text_blocks(rows)),
        strategy=PartitionStrategy.HI_RES,
        infer_table_structure=True,
    )

    (table,) = [e for e in elements if isinstance(e, Table)]
    assert table.text == " ".join(" ".join(row) for row in rows)
    (table_chunk,) = [c for c in chunk_by_title(elements) if isinstance(c, Table)]
    assert table_chunk.text == table.text


@pytest.mark.parametrize(
    ("links", "expected_text"),
    [
        ([], "Item 2022 2021 Revenue 100 90 Costs 40 35"),
        (
            [
                {
                    "bbox": (10, 30, 40, 40),
                    "text": "Revenue",
                    "url": "https://x.io",
                    "start_index": 5,
                }
            ],
            "Item Revenue Costs 2022 100 40 2021 90 35",
        ),
    ],
)
def test_document_to_element_list_reorders_table_text_only_without_links(links, expected_text):
    table = LayoutElement.from_coords(
        0, 0, 200, 100, text="Item Revenue Costs 2022 100 40 2021 90 35", type="Table"
    )
    table.text_as_html = (
        "<table><tr><td>Item</td><td>2022</td><td>2021</td></tr>"
        "<tr><td>Revenue</td><td>100</td><td>90</td></tr>"
        "<tr><td>Costs</td><td>40</td><td>35</td></tr></table>"
    )
    page = PageLayout(number=1, image=MockImage())
    page.elements_array = layout.LayoutElements.from_list([table])

    (element,) = pdf.document_to_element_list(
        DocumentLayout.from_pages([page]), layouts_links=[links]
    )

    assert element.text == expected_text
    assert len(element.metadata.links) == len(links)
    for link in element.metadata.links:
        start = link["start_index"]
        assert element.text[start : start + len(link["text"])] == link["text"]


# As of pdfminer 221105, this pdf throws an error and requires a workaround
# See #2059
def test_partition_pdf_with_bad_color_profile():
    filename = example_doc_path("pdf/pdf-bad-color-space.pdf")
    assert pdf.partition_pdf(filename, strategy="fast")


def test_partition_pdf_with_fast_finds_headers_footers():
    filename = example_doc_path("pdf/header-test-doc.pdf")
    elements = pdf.partition_pdf(filename, strategy="fast")
    assert isinstance(elements[0], Header)
    assert isinstance(elements[-1], Footer)
    assert [element.text for element in elements] == [
        "I Am A Header",
        "Title",
        "Here is a lovely sentences.",
        "I Am A Footer",
    ]


def test_partition_pdf_with_fast_reuses_docs_for_text_repeated_on_later_pages(tmp_path):
    path = tmp_path / "repeated.pdf"
    writer = PdfWriter()
    for _ in range(3):
        writer.append(example_doc_path("pdf/header-test-doc.pdf"))
    writer.write(path)

    for cached in (
        tokenize.word_tokenize,
        tokenize.pos_tag,
        tokenize._tokenize_for_cache,
        tokenize._process_cached,
    ):
        cached.cache_clear()
    nlp = tokenize._get_nlp()
    piped = []

    def recording_pipe(texts, **kwargs):
        piped.append(list(texts))
        return type(nlp).pipe(nlp, piped[-1], **kwargs)

    with (
        mock.patch.object(nlp, "pipe", recording_pipe),
        mock.patch.object(tokenize, "_run_pipeline", side_effect=AssertionError("not batched")),
    ):
        elements = pdf.partition_pdf(str(path), strategy="fast")

    assert piped == [["Title", "Here is a lovely sentences."]]
    page_types = [Header, Title, NarrativeText, Footer]
    assert [type(e) for e in elements] == page_types * 3


def _pdf_with_content(content: str, *annotations: DictionaryObject) -> io.BytesIO:
    """One-page PDF with the given content stream, where `/F1` is Helvetica."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(content.encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    for annotation in annotations:
        writer.add_annotation(page_number=0, annotation=annotation)
    file = io.BytesIO()
    writer.write(file)
    file.seek(0)
    return file


def _pdf_with_text_blocks(*texts: str) -> io.BytesIO:
    """One-page PDF with each text in its own block, clear of the header and footer areas."""
    return _pdf_with_content(
        "\n".join(
            f"BT /F1 12 Tf 72 {600 - 80 * i} Td ({text}) Tj ET" for i, text in enumerate(texts)
        )
    )


def test_partition_pdf_with_fast_keeps_links_separate_for_overlapping_text_boxes():
    """A link under a large stamp lies inside both text boxes, which share its annotation."""
    url = "https://example.com/report"
    file = _pdf_with_content(
        "BT /F1 12 Tf 200 420 Td (Please read the full report today.) Tj ET\n"
        "BT /F1 90 Tf 72 400 Td (OLD DRAFT) Tj ET",
        # -- covers "full report" --
        Link(rect=(285, 419, 339, 428), url=url),
    )

    elements = pdf.partition_pdf(file=file, strategy="fast")

    assert {e.text: e.metadata.links for e in elements} == {
        "Please read the full report today.": [
            {"text": "full report", "url": url, "start_index": 16}
        ],
        "OLD DRAFT": [{"text": "DRAFT", "url": url, "start_index": 4}],
    }


def test_partition_pdf_with_fast_keeps_symbolic_text_out_of_the_nlp_batch():
    file = _pdf_with_text_blocks("The total is shown below.", "$ 1,234.00 / 5.2%", "$ 99.50")

    batches = []

    def recording_batch_process_texts(texts):
        batches.append(list(texts))
        return tokenize.batch_process_texts(batches[-1])

    with mock.patch.object(pdf, "batch_process_texts", recording_batch_process_texts):
        elements = pdf.partition_pdf(file=file, strategy="fast")

    assert batches == [["The total is shown below."]]
    assert [(type(e), e.text) for e in elements] == [
        (NarrativeText, "The total is shown below."),
        (Text, "$ 1,234.00 / 5.2%"),
        (Text, "$ 99.50"),
    ]


def test_partition_pdf_with_fast_ignores_an_invalid_title_threshold_when_no_title_check_runs(
    monkeypatch,
):
    monkeypatch.setenv("UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD", "not a number")
    file = _pdf_with_text_blocks("The total is shown below.", "This is the second paragraph.")

    elements = pdf.partition_pdf(file=file, strategy="fast")

    assert [type(e) for e in elements] == [NarrativeText, NarrativeText]


def test_partition_pdf_with_fast_batches_only_nlp_candidates(monkeypatch):
    filename = example_doc_path("pdf/header-test-doc.pdf")
    real_batch_process_texts = pdf.batch_process_texts
    text_batches = []

    @contextlib.contextmanager
    def recording_batch_process_texts(texts):
        texts = tuple(texts)
        text_batches.append(texts)
        with real_batch_process_texts(texts):
            yield

    monkeypatch.setattr(tokenize, "BATCH_SIZE", 1)
    monkeypatch.setattr(pdf, "batch_process_texts", recording_batch_process_texts)

    elements = pdf.partition_pdf(filename, strategy="fast")

    assert text_batches == [("Title",), ("Here is a lovely sentences.",)]
    assert [element.text for element in elements] == [
        "I Am A Header",
        "Title",
        "Here is a lovely sentences.",
        "I Am A Footer",
    ]


@pytest.mark.parametrize(
    ("filename", "expected_log"),
    [
        # This one is *actually* an invalid PDF document
        ("invalid-pdf-structure-pdfminer-entire-doc.pdf", "Repairing the PDF document ..."),
    ],
)
def test_extractable_elements_repair_invalid_pdf_structure(filename, expected_log, caplog):
    caplog.set_level(logging.INFO)
    assert pdf.extractable_elements(filename=example_doc_path(f"pdf/{filename}"))
    assert expected_log in caplog.text


@pytest.mark.parametrize(
    ("filename", "expected_log"),
    [
        # This one is *not* an invalid PDF document, make sure we
        # don't try to "repair" it unnecessarily
        ("invalid-pdf-structure-pdfminer-one-page.pdf", "Repairing the PDF page 2 ..."),
    ],
)
def test_properly_patch_pdfminer(filename, expected_log, caplog):
    caplog.set_level(logging.INFO)
    assert pdf.extractable_elements(filename=example_doc_path(f"pdf/{filename}"))
    assert expected_log not in caplog.text


def assert_element_extraction(
    elements: list[Element],
    extract_image_block_types: list[str],
    extract_image_block_to_payload: bool,
    tmpdir: str,
):
    extracted_elements: list[list[Element]] = []
    for el_type in extract_image_block_types:
        extracted_elements_by_type: list[Element] = []
        for el in elements:
            if el.category == el_type:
                extracted_elements_by_type.append(el)
        extracted_elements.append(extracted_elements_by_type)

    for extracted_elements_by_type in extracted_elements:
        for i, el in enumerate(extracted_elements_by_type):
            if extract_image_block_to_payload:
                assert el.metadata.image_base64 is not None
                assert el.metadata.image_mime_type == "image/jpeg"
                image_data = base64.b64decode(el.metadata.image_base64)
                assert isinstance(image_data, bytes)
                assert el.metadata.image_path is None
            else:
                basename = "table" if el.category == ElementType.TABLE else "figure"
                expected_image_path = os.path.join(
                    str(tmpdir), f"{basename}-{el.metadata.page_number}-{i + 1}.jpg"
                )
                assert el.metadata.image_path == expected_image_path
                assert os.path.isfile(expected_image_path)
                assert el.metadata.image_base64 is None
                assert el.metadata.image_mime_type is None


@pytest.mark.parametrize("file_mode", ["filename", "rb"])
@pytest.mark.parametrize("extract_image_block_to_payload", [False, True])
def test_partition_pdf_element_extraction(file_mode, extract_image_block_to_payload):
    filename = example_doc_path("pdf/embedded-images-tables.pdf")
    extract_image_block_types = ["Image", "Table"]

    with tempfile.TemporaryDirectory() as tmpdir:
        if file_mode == "filename":
            elements = pdf.partition_pdf(
                filename=filename,
                # Image extraction shouldn't break by setting this
                starting_page_number=20,
                extract_image_block_types=extract_image_block_types,
                extract_image_block_to_payload=extract_image_block_to_payload,
                extract_image_block_output_dir=tmpdir,
            )
        else:
            with open(filename, "rb") as f:
                elements = pdf.partition_pdf(
                    file=f,
                    # Image extraction shouldn't break by setting this
                    starting_page_number=20,
                    extract_image_block_types=extract_image_block_types,
                    extract_image_block_to_payload=extract_image_block_to_payload,
                    extract_image_block_output_dir=tmpdir,
                )
        assert elements[0].metadata.page_number == 20
        assert_element_extraction(
            elements, extract_image_block_types, extract_image_block_to_payload, tmpdir
        )


def test_partition_pdf_always_keep_all_image_elements():
    filename = example_doc_path("pdf/embedded-images.pdf")
    elements = pdf.partition_pdf(
        filename=filename,
        strategy="hi_res",
    )
    image_elements = [el for el in elements if el.category == ElementType.IMAGE]
    assert len(image_elements) == 3


@pytest.fixture()
def expected_element_ids_for_fast_strategy():
    return [
        "27a6cb3e5a4ad399b2f865729bbd3840",
        "a90a54baba0093296a013d26b7acbc17",
        "9be424e2d151dac4b5f36a85e9bbfe65",
        "4631da875fb4996c63b2d80cea6b588e",
        "6264f4eda97a049f4710f9bea0c01cbd",
        "abded7b2ff3a5542c88b4a831755ec24",
        "b781ea5123cb31e0571391b7b42cac75",
        "033f27d2618ba4cda9068b267b5a731e",
        "8982a12fcced30dd12ccbf61d14f30bf",
        "41af2fd5df0cf47aa7e8ecca200d3ac6",
    ]


@pytest.fixture()
def expected_element_ids_for_hi_res_strategy():
    return [
        "27a6cb3e5a4ad399b2f865729bbd3840",
        "a90a54baba0093296a013d26b7acbc17",
        "9be424e2d151dac4b5f36a85e9bbfe65",
        "4631da875fb4996c63b2d80cea6b588e",
        "6264f4eda97a049f4710f9bea0c01cbd",
        "abded7b2ff3a5542c88b4a831755ec24",
        "b781ea5123cb31e0571391b7b42cac75",
        "033f27d2618ba4cda9068b267b5a731e",
        "8982a12fcced30dd12ccbf61d14f30bf",
        "41af2fd5df0cf47aa7e8ecca200d3ac6",
    ]


@pytest.fixture()
def expected_element_ids_for_ocr_strategy():
    return [
        "272ab65cbe81795161128aea59599d83",
        "b38affd7bbbb3dddf5c85ba8b14d380d",
        "65903214d456b8b3cba6faa6714bd9ba",
        "5b41ceae05dcfaeeac32ff8e82dc2ff1",
        "6582fc6c6c595225feeddcc3263f0ae3",
        "64b610c8f4274f1ce2175bf30814409d",
        "8edde8bf2d3a68370dc4bd142c408ca4",
        "a052bc17696043efce2e4f4f28393a83",
    ]


@pytest.fixture()
def expected_ids(request):
    return request.getfixturevalue(request.param)


@pytest.mark.parametrize(
    ("strategy", "expected_ids"),
    [
        (PartitionStrategy.FAST, "expected_element_ids_for_fast_strategy"),
        (PartitionStrategy.HI_RES, "expected_element_ids_for_hi_res_strategy"),
        (PartitionStrategy.OCR_ONLY, "expected_element_ids_for_ocr_strategy"),
    ],
    indirect=["expected_ids"],
)
def test_unique_and_deterministic_element_ids(strategy, expected_ids):
    elements = pdf.partition_pdf(
        example_doc_path("pdf/fake-memo-with-duplicate-page.pdf"),
        strategy=strategy,
        starting_page_number=2,
    )
    ids = [element.id for element in elements]
    assert ids == expected_ids, "Element IDs do not match expected IDs"


@pytest.mark.parametrize("is_path", [True, False])
@pytest.mark.parametrize(
    ("example_doc", "doc_pages"),
    [
        ("pdf/layout-parser-paper-fast.pdf", 2),
        ("img/DA-1p.png", 1),
    ],
)
def test_analysis_artifacts_saved(is_path: bool, example_doc: str, doc_pages: int):
    with tempfile.TemporaryDirectory() as temp_dir:
        file = None
        filename = example_doc_path(example_doc)
        is_image = not Path(filename).suffix.endswith("pdf")
        if not is_path:
            file = open(filename, "rb")  # noqa: SIM115
            filename = None
        pdf.partition_pdf(
            filename=filename,
            file=file,
            is_image=is_image,
            strategy=PartitionStrategy.HI_RES,
            analysis=True,
            analyzed_image_output_dir_path=temp_dir,
        )

        analysis_dir = Path(temp_dir)
        file_analysis_root = None
        if is_path:
            file_analysis_root = analysis_dir / "analysis" / Path(example_doc).stem
        else:
            # if file is not a path, the filename is None and the analysis directory
            # for the document is generated
            generated_file_stem_path = list((analysis_dir / "analysis").iterdir())[0]
            if is_image:
                assert "image" in generated_file_stem_path.name
            else:
                assert "pdf" in generated_file_stem_path.name
            file_analysis_root = generated_file_stem_path
        layout_dump_dir = file_analysis_root / "layout_dump"
        assert layout_dump_dir.exists()
        layout_dump_files = list(layout_dump_dir.iterdir())

        expected_layout_dumps = ["object_detection", "ocr", "pdfminer", "final"]
        assert len(layout_dump_files) == len(expected_layout_dumps)

        for expected_layout_dump in expected_layout_dumps:
            assert (layout_dump_dir / f"{expected_layout_dump}.json").exists()

        bboxes_dir = file_analysis_root / "bboxes"
        assert bboxes_dir.exists()
        bboxes_files = list(bboxes_dir.iterdir())

        expected_renders = ["od_model", "ocr", "pdfminer", "final"]
        assert len(bboxes_files) == doc_pages * len(expected_renders)

        expected_pages = range(1, doc_pages + 1)
        for el in expected_renders:
            for page in expected_pages:
                assert bboxes_dir / f"page{page}_layout_{el}.png" in bboxes_files
        if file:
            file.close()


def test_analysis_bboxes_are_drawn_on_pages_rendered_at_pdf_image_dpi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    # the caption is a strip added above the page, which would change the image height
    monkeypatch.setenv("ANALYSIS_BBOX_DRAW_CAPTION", "false")

    pdf.partition_pdf(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        strategy=PartitionStrategy.HI_RES,
        analysis=True,
        analyzed_image_output_dir_path=str(tmp_path),
        pdf_image_dpi=100,
    )

    file_analysis_root = tmp_path / "analysis" / "layout-parser-paper-fast"
    od_layout_dump = json.loads(
        (file_analysis_root / "layout_dump" / "object_detection.json").read_text()
    )
    for page in od_layout_dump["pages"]:
        layout_page_size = (page["size"]["width"], page["size"]["height"])
        page_render = file_analysis_root / "bboxes" / f"page{page['number']}_layout_od_model.png"
        with Image.open(page_render) as image:
            assert image.size == layout_page_size == (850, 1100)


@pytest.mark.parametrize(
    ("filename", "pdf_hi_res_max_pages", "expected_error"),
    [
        ("pdf/layout-parser-paper-with-empty-pages.pdf", None, False),
        ("pdf/layout-parser-paper-with-empty-pages.pdf", 3, True),
        ("pdf/reliance.pdf", 3, False),
        ("pdf/reliance.pdf", 2, True),
        ("img/DA-1p.jpg", None, False),
        ("img/DA-1p.jpg", 2, False),
    ],
)
def test_pdf_hi_res_max_pages_argument(filename, pdf_hi_res_max_pages, expected_error):
    is_image = not Path(filename).suffix.endswith("pdf")
    if not expected_error:
        pdf.partition_pdf_or_image(
            filename=example_doc_path(filename),
            strategy=PartitionStrategy.HI_RES,
            pdf_hi_res_max_pages=pdf_hi_res_max_pages,
            is_image=is_image,
        )

    else:
        with pytest.raises(PageCountExceededError):
            pdf.partition_pdf_or_image(
                filename=example_doc_path(filename),
                strategy=PartitionStrategy.HI_RES,
                pdf_hi_res_max_pages=pdf_hi_res_max_pages,
                is_image=is_image,
            )


def test_is_pdf_too_complex_skips_small_file_size():
    assert not pdf.is_pdf_too_complex(file=b"tiny", min_file_size_bytes=10)


def test_is_pdf_too_complex_inspects_small_files_by_default():
    """A small compressed file can still declare huge decoded content, so the default
    (min_file_size_bytes=0) must inspect it rather than skip on file size."""

    # One 100 KB stream referenced 9,000 times: a ~55 KB file, ~900 MB nominal decoded.
    stream = DecodedStreamObject()
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    stream._data = zlib.compress(b"\x00" * 100_000)
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    ref = writer._add_object(stream)
    writer.pages[0][NameObject("/Contents")] = ArrayObject([ref for _ in range(9_000)])
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()

    assert len(data) < 1024 * 1024  # under the old 1 MB skip threshold
    assert pdf.is_pdf_too_complex(file=data)  # defaults; no min_file_size_bytes override


def test_is_pdf_too_complex_detects_vector_heavy_page():
    class MockStream:
        def get_data(self):
            return b" ".join([b"m"] * 120 + [b"Tj"] * 2)

    reader = mock.Mock()
    reader.pages = [{"/Contents": MockStream()}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.is_pdf_too_complex(
            file=b"x" * 20,
            max_graphics_ops=100,
            min_graphics_to_text_ratio=20.0,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
        )


def test_is_pdf_too_complex_skips_pages_without_contents():
    reader = mock.Mock()
    reader.pages = [{"/Contents": None}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert not pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
        )


def test_is_pdf_too_complex_skips_small_content_streams():
    class MockStream:
        def get_data(self):
            return b"m Tj"

    reader = mock.Mock()
    reader.pages = [{"/Contents": MockStream()}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert not pdf.is_pdf_too_complex(
            file=b"x" * 20,
            max_graphics_ops=1,
            min_graphics_to_text_ratio=1.0,
            min_file_size_bytes=1,
            min_raw_stream_bytes=20,
        )


def test_is_pdf_too_complex_restores_file_cursor_position():
    file = io.BytesIO(b"x" * 20)
    file.seek(7)

    reader = mock.Mock()
    reader.pages = []

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert not pdf.is_pdf_too_complex(
            file=file,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
        )

    assert file.tell() == 7


def test_is_pdf_too_complex_returns_false_for_normal_pdf():
    assert not pdf.is_pdf_too_complex(filename=example_doc_path("pdf/layout-parser-paper.pdf"))


def _pdf_with_content_stream_array(
    per_stream_payload: bytes,
    num_streams: int,
    *,
    indirect_array: bool = False,
) -> bytes:
    """One-page PDF whose ``/Contents`` is an array of ``num_streams`` FlateDecode streams
    (small file, huge decoded output -- CVE-2026-33123). pypdf private API keeps it small."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    compressed = zlib.compress(per_stream_payload)

    refs = ArrayObject()
    for _ in range(num_streams):
        stream = DecodedStreamObject()
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        stream._data = compressed
        refs.append(writer._add_object(stream))

    contents = writer._add_object(refs) if indirect_array else refs
    writer.pages[0][NameObject("/Contents")] = contents

    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("indirect_array", [False, True], ids=["direct", "indirect"])
def test_is_pdf_too_complex_flags_graphics_heavy_content_array(indirect_array):
    """A direct or indirect array of graphics-heavy streams is flagged too complex.
    The indirect case guards the dereference: it used to skip the array branch."""

    payload = b" ".join([b"m"] * 400 + [b"Tj"] * 2)  # graphics-heavy, ratio 200:1
    data = _pdf_with_content_stream_array(payload, num_streams=300, indirect_array=indirect_array)

    assert pdf.is_pdf_too_complex(
        file=data,
        max_graphics_ops=100,
        min_graphics_to_text_ratio=20.0,
        min_file_size_bytes=1,
        min_raw_stream_bytes=1,
    )


def test_is_pdf_too_complex_bounds_array_of_many_streams():
    """CVE-2026-33123 regression: a ~2 MB file whose array decodes to ~900 MB ran for
    minutes / OOM'd on the old `bytes +=`; the fix caps it and returns almost at once."""

    data = _pdf_with_content_stream_array(b"\x00" * 100_000, num_streams=9_000)
    assert len(data) < 10 * 1024 * 1024  # small file, huge nominal decoded size

    start = time.perf_counter()
    result = pdf.is_pdf_too_complex(file=data, min_file_size_bytes=1, min_raw_stream_bytes=1)
    elapsed = time.perf_counter() - start

    # Decoded content blows past the 50 MB per-page cap, so the page fails closed.
    assert result is True
    assert elapsed < 10.0, f"is_pdf_too_complex took {elapsed:.2f}s -- accumulation is not bounded"


def test_is_pdf_too_complex_caps_content_array_entries():
    """An array of many empty/tiny streams cannot force unbounded work: the entry-count
    cap short-circuits before any stream is decoded, and the page fails closed."""

    call_count = 0

    class EmptyStream:
        def get_data(self):
            nonlocal call_count
            call_count += 1
            return b""

    num_streams = 50_000
    contents = ArrayObject([EmptyStream() for _ in range(num_streams)])

    reader = mock.Mock()
    reader.pages = [{"/Contents": contents}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        result = pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_content_stream_array_entries=10_000,
        )

    assert result is True
    assert call_count == 0  # cap checked against len(contents) before any decode


def test_is_pdf_too_complex_caps_oversized_stream_before_copy():
    """A stream over the byte cap fails closed before being copied/scanned, in both the
    array and standalone branches."""

    class BigStream:
        def get_data(self):
            return b"a" * 25_000

    # Array branch: oversized entry trips the cap on the first item.
    array_stream = BigStream()
    reader = mock.Mock()
    reader.pages = [{"/Contents": ArrayObject([array_stream, BigStream(), BigStream()])}]
    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_raw_stream_bytes=10_000,
        )

    # Standalone (non-array) branch: oversized single stream also fails closed.
    single_stream = BigStream()
    reader.pages = [{"/Contents": single_stream}]
    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_raw_stream_bytes=10_000,
        )


def test_is_pdf_too_complex_bounds_total_bytes_across_pages():
    """Pages sharing one array stay under the per-page cap, so only the document byte
    budget can fail them closed once the decoded total exceeds it."""

    # Graphics-light filler so no page trips the ratio -- the byte budget must be what fails.
    payload = b"\x00" * 40_000  # 40 KB per page, well under the per-page cap
    stream = DecodedStreamObject()
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    stream._data = zlib.compress(payload)

    writer = PdfWriter()
    shared_ref = writer._add_object(stream)  # one stream, referenced by every page
    for _ in range(10):
        writer.add_blank_page(width=200, height=200)
        writer.pages[-1][NameObject("/Contents")] = ArrayObject([shared_ref])
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()

    # 250 KB budget below the 400 KB document total -> fail closed.
    assert pdf.is_pdf_too_complex(
        file=data,
        min_file_size_bytes=1,
        min_raw_stream_bytes=1,
        max_raw_stream_bytes=1_000_000,
        max_total_stream_bytes=250_000,
    )


def test_is_pdf_too_complex_document_budget_survives_decode_errors():
    """Bytes are charged per decoded stream, so a `[valid, raises]` array still counts
    the valid stream -- a mid-page decode error can't discard the accounting."""

    good = DecodedStreamObject()
    good[NameObject("/Filter")] = NameObject("/FlateDecode")
    good._data = zlib.compress(b"\x00" * 90_000)  # decodes to 90 KB

    bad = DecodedStreamObject()
    bad[NameObject("/Filter")] = NameObject("/UnknownBogusFilter")  # get_data() raises
    bad._data = b"garbage"

    writer = PdfWriter()
    good_ref = writer._add_object(good)
    bad_ref = writer._add_object(bad)
    shared_ref = writer._add_object(ArrayObject([good_ref, bad_ref]))
    for _ in range(10):
        writer.add_blank_page(width=200, height=200)
        writer.pages[-1][NameObject("/Contents")] = shared_ref
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()

    # Two valid 90 KB streams exceed the 150 KB budget despite each page's second raising.
    assert pdf.is_pdf_too_complex(
        file=data,
        min_file_size_bytes=1,
        min_raw_stream_bytes=1,
        max_raw_stream_bytes=100_000,
        max_total_stream_bytes=150_000,
    )


@pytest.mark.parametrize("array_contents", [False, True], ids=["standalone", "array"])
def test_is_pdf_too_complex_fails_closed_on_decoder_limit(array_contents):
    """A stream that raises LimitReachedError (pypdf's decode-limit, e.g. a compression
    bomb) fails the page closed rather than being skipped and handed to PDFMiner."""

    class BombStream:
        def get_data(self):
            raise LimitReachedError("Limit reached while decompressing.")

    contents = ArrayObject([BombStream()]) if array_contents else BombStream()
    reader = mock.Mock()
    reader.pages = [{"/Contents": contents}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
        )


def test_is_pdf_too_complex_unreadable_stream_does_not_skip_rest_of_page():
    """One stream that fails to decode skips only itself; the remaining streams on the
    page are still inspected, so a bad sibling can't mask an over-cap stream."""

    class BadStream:
        def get_data(self):
            raise NotImplementedError("unsupported filter")

    class ValidStream:
        def get_data(self):
            return b"a" * 20_000  # over the 10 KB cap below

    reader = mock.Mock()
    reader.pages = [{"/Contents": ArrayObject([BadStream(), ValidStream()])}]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        # Old behavior skipped the whole page on the bad stream and returned False.
        assert pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_raw_stream_bytes=10_000,
        )


def test_is_pdf_too_complex_bounds_total_entries_across_pages():
    """The document entry budget bounds total streams decoded, so empty streams (which
    never move the byte budget) can't scale work with page count."""

    get_data_calls = 0

    class EmptyStream:
        def get_data(self):
            nonlocal get_data_calls
            get_data_calls += 1
            return b""

    # One 1,000-entry array (under the 10,000 per-page cap) shared by every page.
    shared = ArrayObject([EmptyStream() for _ in range(1_000)])
    reader = mock.Mock()
    reader.pages = [{"/Contents": shared} for _ in range(100)]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        result = pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_content_stream_array_entries=10_000,  # per-page cap NOT hit (1,000 < 10,000)
            max_total_array_entries=5_000,
        )

    assert result is True  # fail closed once the entry budget is exhausted
    assert get_data_calls == 5_000  # bounded by the budget, not the 100k possible decodes


def test_is_pdf_too_complex_charges_non_stream_entries_to_budget():
    """The entry budget charges every slot, so a shared array of non-stream objects
    (nulls) is bounded too -- charging only streams left traversal scaling with pages."""

    # 9,999 non-stream entries (under the 10,000 per-page cap), shared across many pages.
    shared = ArrayObject([NullObject() for _ in range(9_999)])
    reader = mock.Mock()
    reader.pages = [{"/Contents": shared} for _ in range(200)]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        result = pdf.is_pdf_too_complex(
            file=b"x" * 20,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_content_stream_array_entries=10_000,  # per-page cap NOT hit (9,999 < 10,000)
            max_total_array_entries=1,
        )

    # Fails closed on page 1; the pre-fix code charged only streams and returned False.
    assert result is True


def _vector_heavy_pdf_with_text(text: str) -> bytes:
    """One-page PDF with a line of real text over 4,000 line strokes: ~140 KB of decoded
    content and 12,000 graphics operators, vector-heavy under the default thresholds."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    strokes = b"".join(
        b"%.2f 100.00 m %.2f 700.00 l S\n" % (x, x) for x in (72 + (i % 468) for i in range(4_000))
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 24 Tf 72 740 Td (" + text.encode() + b") Tj ET\n" + strokes)
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_pdf_complexity_reports_vector_heavy_page():
    data = _vector_heavy_pdf_with_text("Site plan")

    assert pdf.pdf_complexity(file=data) is pdf.PdfComplexity.VECTOR_HEAVY


def test_pdf_complexity_reports_exceeded_limits():
    data = _vector_heavy_pdf_with_text("Site plan")

    assert pdf.pdf_complexity(file=data, max_raw_stream_bytes=1_000) is (
        pdf.PdfComplexity.EXCEEDS_LIMITS
    )


class _StubStream:
    def __init__(self, data: bytes):
        self.data = data

    def get_data(self):
        return self.data


class _DecodeLimitStream:
    def get_data(self):
        raise LimitReachedError("Limit reached while decompressing.")


_VECTOR_HEAVY_OPS = b"0 0 m 1 1 l S\n" * 4_000  # 12,000 graphics ops, no text ops, ~56 KB

_LIMIT_KWARGS = {
    "min_file_size_bytes": 1,
    "min_raw_stream_bytes": 1,
    "max_raw_stream_bytes": 100_000,
    "max_content_stream_array_entries": 10,
    "max_total_stream_bytes": 100_000,
    "max_total_array_entries": 5,
}


@pytest.mark.parametrize(
    "over_limit_contents",
    [
        pytest.param(lambda: _StubStream(b"\x00" * 200_000), id="page-bytes"),
        pytest.param(lambda: ArrayObject([_StubStream(b"")] * 11), id="page-entries"),
        pytest.param(lambda: _StubStream(b"\x00" * 60_000), id="total-bytes"),
        pytest.param(lambda: ArrayObject([_StubStream(b"")] * 8), id="total-entries"),
        pytest.param(_DecodeLimitStream, id="decode-limit-stream"),
        pytest.param(lambda: ArrayObject([_DecodeLimitStream()]), id="decode-limit-array"),
    ],
)
@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_pdf_complexity_limits_take_precedence_over_vector_heavy_page(
    over_limit_contents, vector_heavy_first
):
    pages = [{"/Contents": _StubStream(_VECTOR_HEAVY_OPS)}, {"/Contents": over_limit_contents()}]
    reader = mock.Mock()
    reader.pages = pages if vector_heavy_first else pages[::-1]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.pdf_complexity(file=b"x" * 20, **_LIMIT_KWARGS) is (
            pdf.PdfComplexity.EXCEEDS_LIMITS
        )


def test_pdf_complexity_reports_vector_heavy_after_scanning_every_page():
    get_data_calls = 0

    class CountingStream(_StubStream):
        def get_data(self):
            nonlocal get_data_calls
            get_data_calls += 1
            return super().get_data()

    reader = mock.Mock()
    reader.pages = [{"/Contents": CountingStream(_VECTOR_HEAVY_OPS)}] + [
        {"/Contents": CountingStream(b"\x00" * 100)} for _ in range(3)
    ]

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.pdf_complexity(file=b"x" * 20, **_LIMIT_KWARGS) is (
            pdf.PdfComplexity.VECTOR_HEAVY
        )
    assert get_data_calls == 4


def test_pdf_complexity_keeps_vector_heavy_verdict_when_a_later_page_fails_to_load():
    class FailingPages:
        def __bool__(self):
            return True

        def __iter__(self):
            yield {"/Contents": _StubStream(_VECTOR_HEAVY_OPS)}
            raise IndexError("page tree is shorter than /Count")

    reader = mock.Mock()
    reader.pages = FailingPages()

    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        assert pdf.pdf_complexity(file=b"x" * 20, **_LIMIT_KWARGS) is (
            pdf.PdfComplexity.VECTOR_HEAVY
        )


def _flate_stream(payload: bytes, filter_name: str = "/FlateDecode") -> DecodedStreamObject:
    stream = DecodedStreamObject()
    stream[NameObject("/Filter")] = NameObject(filter_name)
    stream._data = zlib.compress(payload)
    return stream


def _pdf_with_vector_heavy_page_and_shared_contents(
    shared_items: list[DecodedStreamObject], n_shared_pages: int, vector_heavy_first: bool
) -> bytes:
    """A vector-heavy page plus `n_shared_pages` pages that all reference one `/Contents` array."""
    writer = PdfWriter()
    vector_heavy_ref = writer._add_object(_flate_stream(_VECTOR_HEAVY_OPS))
    shared_ref = writer._add_object(ArrayObject([writer._add_object(i) for i in shared_items]))
    contents = [shared_ref] * n_shared_pages
    contents.insert(0 if vector_heavy_first else len(contents), vector_heavy_ref)
    for page_contents in contents:
        writer.add_blank_page(width=200, height=200)
        writer.pages[-1][NameObject("/Contents")] = page_contents
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_pdf_complexity_charges_shared_contents_after_vector_heavy_page(vector_heavy_first):
    # -- 56 KB vector-heavy page plus ten pages sharing one 40 KB stream: 456 KB decoded --
    data = _pdf_with_vector_heavy_page_and_shared_contents(
        [_flate_stream(b"\x00" * 40_000)], n_shared_pages=10, vector_heavy_first=vector_heavy_first
    )

    assert (
        pdf.pdf_complexity(
            file=data,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_total_stream_bytes=250_000,
        )
        is pdf.PdfComplexity.EXCEEDS_LIMITS
    )


@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_pdf_complexity_charges_streams_beside_decode_errors_after_vector_heavy_page(
    vector_heavy_first,
):
    # -- each shared array holds a valid 90 KB stream and one whose filter fails to decode --
    data = _pdf_with_vector_heavy_page_and_shared_contents(
        [_flate_stream(b"\x00" * 90_000), _flate_stream(b"garbage", "/UnknownBogusFilter")],
        n_shared_pages=2,
        vector_heavy_first=vector_heavy_first,
    )

    assert (
        pdf.pdf_complexity(
            file=data,
            min_file_size_bytes=1,
            min_raw_stream_bytes=1,
            max_total_stream_bytes=200_000,
        )
        is pdf.PdfComplexity.EXCEEDS_LIMITS
    )


def _two_page_pdf(first: bytes, second: bytes) -> bytes:
    writer = PdfWriter()
    for payload in (first, second):
        stream = DecodedStreamObject()
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        stream._data = zlib.compress(payload)
        writer.add_blank_page(width=612, height=792)
        writer.pages[-1][NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_partition_pdf_fast_rejects_over_limit_page_after_vector_heavy_page(
    monkeypatch, vector_heavy_first
):
    vector_heavy = _VECTOR_HEAVY_OPS * 2  # over the default 100 KB scan threshold
    over_limit = b"\x00" * (pdf.DEFAULT_MAX_RAW_STREAM_BYTES + 1)
    pages = (vector_heavy, over_limit) if vector_heavy_first else (over_limit, vector_heavy)
    data = _two_page_pdf(*pages)
    extractable_elements = mock.Mock(return_value=[])
    monkeypatch.setattr(pdf, "extractable_elements", extractable_elements)

    with pytest.raises(UnprocessableEntityError, match="decoding limits"):
        pdf.partition_pdf(file=io.BytesIO(data), strategy=PartitionStrategy.FAST)

    extractable_elements.assert_not_called()


def test_partition_pdf_fast_extracts_text_from_vector_heavy_pdf():
    data = _vector_heavy_pdf_with_text("Site plan")

    elements = pdf.partition_pdf(file=io.BytesIO(data), strategy=PartitionStrategy.FAST)

    assert "Site plan" in [element.text for element in elements]


def test_partition_pdf_fast_rejects_pdf_over_decoding_limits(monkeypatch):
    monkeypatch.setattr(
        pdf, "_scan_pdf_complexity", lambda **kwargs: (pdf.PdfComplexity.EXCEEDS_LIMITS, None)
    )

    with pytest.raises(UnprocessableEntityError, match="decoding limits"):
        pdf.partition_pdf(
            filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
            strategy=PartitionStrategy.FAST,
        )


@pytest.mark.parametrize("complexity", list(pdf.PdfComplexity))
@pytest.mark.parametrize(
    ("strategy", "partitioner"),
    [
        (PartitionStrategy.AUTO, "_partition_pdf_or_image_with_ocr"),
        (PartitionStrategy.HI_RES, "_partition_pdf_or_image_local"),
    ],
)
def test_partition_pdf_skips_text_extraction_for_complex_pdf(
    monkeypatch, complexity, strategy, partitioner
):
    monkeypatch.setattr(pdf, "_scan_pdf_complexity", lambda **kwargs: (complexity, None))
    open_pages = mock.Mock(return_value=[])
    monkeypatch.setattr(pdf, "open_pdfminer_pages_generator", open_pages)

    with mock.patch.object(pdf, partitioner, return_value=[Text("Hello there!")]) as mock_partition:
        pdf.partition_pdf(
            filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"), strategy=strategy
        )

    open_pages.assert_not_called()
    mock_partition.assert_called_once()


_DRAWING = _VECTOR_HEAVY_OPS * 2  # over the default 100 KB scan threshold


def _text_ops(text: str) -> bytes:
    return b"BT /F1 24 Tf 72 700 Td (" + text.encode() + b") Tj ET\n"


def _writer_with_pages(*page_contents: bytes) -> PdfWriter:
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for payload in page_contents:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        page[NameObject("/Contents")] = writer._add_object(_flate_stream(payload))
    return writer


def _pdf_bytes(writer: PdfWriter) -> bytes:
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.fixture
def hi_res_text_layer(monkeypatch):
    """Runs `hi_res` without a layout model or OCR; returns the text layer it merges, per page."""

    def run(data: bytes, **kwargs) -> list[list[str]]:
        text_layers = []

        def merge(inferred_document_layout, extracted_layout, **kwargs):
            text_layers.append([[str(t).strip() for t in page.texts] for page in extracted_layout])
            return inferred_document_layout

        no_layout = DocumentLayout.from_pages([])
        monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: False)
        monkeypatch.setattr(layout, "process_data_with_model", lambda *args, **kwargs: no_layout)
        monkeypatch.setattr(pdfminer_processing, "merge_inferred_with_extracted_layout", merge)
        monkeypatch.setattr(ocr, "process_data_with_ocr", lambda *args, **kwargs: no_layout)
        pdf.partition_pdf(file=io.BytesIO(data), strategy=PartitionStrategy.HI_RES, **kwargs)
        assert len(text_layers) == 1
        return text_layers[0]

    return run


@pytest.fixture
def pages_read_by_pdfminer(monkeypatch):
    """Object numbers of the pages PDFMiner interprets while the test runs."""
    object_numbers = []
    process_page = CustomPDFPageInterpreter.process_page

    def recording_process_page(self, page):
        object_numbers.append(page.pageid)
        process_page(self, page)

    monkeypatch.setattr(CustomPDFPageInterpreter, "process_page", recording_process_page)
    return object_numbers


@pytest.mark.parametrize("drawing_index", [0, 1, 2], ids=["first", "middle", "last"])
def test_partition_pdf_hi_res_keeps_the_text_layer_beside_a_vector_heavy_page(
    hi_res_text_layer, pages_read_by_pdfminer, drawing_index
):
    contents = [_text_ops(f"Page {i}") for i in range(3)]
    contents[drawing_index] += _DRAWING
    writer = _writer_with_pages(*contents)
    expected = [["Page 0"], ["Page 1"], ["Page 2"]]
    expected[drawing_index] = []

    assert hi_res_text_layer(_pdf_bytes(writer)) == expected
    drawing = writer.pages[drawing_index].indirect_reference.idnum
    assert drawing not in pages_read_by_pdfminer


def test_partition_pdf_hi_res_ignores_the_text_layer_when_only_a_vector_heavy_page_has_text(
    hi_res_text_layer,
):
    """As for any other PDF, `hi_res` uses the text layer only if some page it can read has text."""
    writer = _writer_with_pages(_text_ops("Drawing") + _DRAWING, b"0 0 m 1 1 l S")

    assert hi_res_text_layer(_pdf_bytes(writer)) == []


def _over_entry_limit(writer: PdfWriter) -> ArrayObject:
    empty = writer._add_object(_flate_stream(b""))
    return ArrayObject([empty] * (pdf.DEFAULT_MAX_CONTENT_STREAM_ARRAY_ENTRIES + 1))


@pytest.mark.parametrize(
    "last_page_contents",
    [
        pytest.param(_over_entry_limit, id="over-limit"),
        pytest.param(lambda writer: _flate_stream(b"", "/UnknownBogusFilter"), id="undecodable"),
        pytest.param(lambda writer: _flate_stream(_DRAWING), id="vector-heavy"),
    ],
)
def test_partition_pdf_hi_res_does_not_open_pdfminer_when_no_page_is_known_to_be_safe(
    hi_res_text_layer, monkeypatch, last_page_contents
):
    writer = _writer_with_pages(_DRAWING, b"")
    writer.pages[1][NameObject("/Contents")] = writer._add_object(last_page_contents(writer))
    open_pages = mock.Mock(return_value=[])
    monkeypatch.setattr(pdf, "open_pdfminer_pages_generator", open_pages)
    monkeypatch.setattr(pdfminer_processing, "open_pdfminer_pages_generator", open_pages)

    assert hi_res_text_layer(_pdf_bytes(writer)) == []
    open_pages.assert_not_called()


@pytest.mark.parametrize("damage", ["repeated-page", "page-without-type"])
def test_partition_pdf_hi_res_never_reads_a_vector_heavy_page_that_pdfminer_numbers_differently(
    hi_res_text_layer, pages_read_by_pdfminer, damage
):
    """pypdf lists the first page of these files where PDFMiner does not, so the drawing is page 3
    to one and page 2 to the other."""
    writer = _writer_with_pages(_text_ops("One"), _text_ops("Two"), _DRAWING, _text_ops("Four"))
    drawing = writer.pages[2].indirect_reference.idnum
    if damage == "repeated-page":
        kids = writer.root_object["/Pages"]["/Kids"]
        kids[1] = kids[0]
    else:
        del writer.pages[0]["/Type"]
    data = _pdf_bytes(writer)
    pypdf_pages = [p.indirect_reference.idnum for p in PdfReader(io.BytesIO(data)).pages]
    pdfminer_pages = [p.pageid for p in PDFPage.get_pages(io.BytesIO(data))]
    assert (pypdf_pages.index(drawing), pdfminer_pages.index(drawing)) == (2, 1)

    assert hi_res_text_layer(data) == []
    assert drawing not in pages_read_by_pdfminer


def test_partition_pdf_auto_still_uses_ocr_for_a_pdf_with_one_vector_heavy_page(
    pages_read_by_pdfminer,
):
    data = _pdf_bytes(_writer_with_pages(_text_ops("One"), _DRAWING))

    with mock.patch.object(pdf, "_partition_pdf_or_image_with_ocr", return_value=[]) as mock_ocr:
        pdf.partition_pdf(file=io.BytesIO(data), strategy=PartitionStrategy.AUTO)

    mock_ocr.assert_called_once()
    assert pages_read_by_pdfminer == []


class _StubPage(dict):
    def __init__(self, contents, object_number: int | None = 1):
        super().__init__({"/Contents": contents})
        if object_number is not None:
            self.indirect_reference = SimpleNamespace(idnum=object_number)


class _RaisingStream:
    def get_data(self):
        raise NotImplementedError("unsupported filter")


class _UnresolvableContents:
    def get_object(self):
        raise ValueError("broken reference")


def _scan_stub_pages(pages, **kwargs):
    reader = mock.Mock(pages=pages)
    with mock.patch.object(pdf, "PdfReader", return_value=reader):
        return pdf._scan_pdf_complexity(file=b"x" * 20, **{**_LIMIT_KWARGS, **kwargs})


def test_scan_pdf_complexity_reports_every_vector_heavy_page():
    pages = [
        _StubPage(_StubStream(data), object_number=10 + i)
        for i, data in enumerate([_VECTOR_HEAVY_OPS, b"Tj", _VECTOR_HEAVY_OPS, b"Tj"])
    ]

    assert _scan_stub_pages(pages, max_total_stream_bytes=1_000_000) == (
        pdf.PdfComplexity.VECTOR_HEAVY,
        PagesToSkip(indexes=frozenset({0, 2}), page_object_numbers=(10, 11, 12, 13)),
    )


@pytest.mark.parametrize(
    "unchecked_page",
    [
        pytest.param(lambda: _StubPage(_RaisingStream()), id="undecodable-stream"),
        pytest.param(
            lambda: _StubPage(ArrayObject([_StubStream(b""), _RaisingStream()])),
            id="undecodable-stream-in-array",
        ),
        pytest.param(lambda: _StubPage(ArrayObject([NullObject()])), id="not-a-stream-in-array"),
        pytest.param(lambda: _StubPage(NullObject()), id="not-a-stream"),
        pytest.param(lambda: _StubPage(_UnresolvableContents()), id="unresolvable-contents"),
        pytest.param(lambda: _StubPage(_StubStream(b""), object_number=None), id="inline-page"),
    ],
)
@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_scan_pdf_complexity_offers_no_pages_to_read_if_one_was_not_checked(
    unchecked_page, vector_heavy_first
):
    readable_page = _StubPage(_StubStream(b"Tj"))
    pages = [_StubPage(_StubStream(_VECTOR_HEAVY_OPS)), readable_page, unchecked_page()]

    assert _scan_stub_pages(pages if vector_heavy_first else pages[::-1]) == (
        pdf.PdfComplexity.VECTOR_HEAVY,
        None,
    )


def test_scan_pdf_complexity_does_not_trust_the_page_count_or_an_interrupted_scan():
    """A PDF can declare any number of pages, so nothing may be sized by it. pypdf raises when it
    runs out of actual pages, which must not discard the vector-heavy page it already found."""

    class MiscountedPages:
        length_reads = 0

        def __len__(self):
            self.length_reads += 1
            return 3

        def __iter__(self):
            yield _StubPage(_StubStream(_VECTOR_HEAVY_OPS))
            yield _StubPage(_StubStream(b"Tj"))
            raise IndexError("page tree is shorter than /Count")

    pages = MiscountedPages()

    assert _scan_stub_pages(pages) == (pdf.PdfComplexity.VECTOR_HEAVY, None)
    assert pages.length_reads == 1  # only to see whether the PDF has any pages


@pytest.mark.parametrize("vector_heavy_first", [True, False])
def test_scan_pdf_complexity_stops_at_the_first_page_over_the_entry_limit(vector_heavy_first):
    """Every page has its own oversized array, so going on would load one after another."""
    resolved = []

    class IndirectContents:
        def __init__(self, name, contents):
            self.name, self.contents = name, contents

        def get_object(self):
            resolved.append(self.name)
            return self.contents

    oversized = [_StubPage(IndirectContents(i, ArrayObject([NullObject()] * 11))) for i in range(5)]
    drawing = _StubPage(IndirectContents("drawing", _StubStream(_VECTOR_HEAVY_OPS)))
    pages = [drawing, *oversized] if vector_heavy_first else [*oversized, drawing]

    assert _scan_stub_pages(pages) == (pdf.PdfComplexity.EXCEEDS_LIMITS, None)
    assert resolved == (["drawing", 0] if vector_heavy_first else [0])


def test_document_to_element_list_omits_coord_system_when_coord_points_absent():
    # TODO (yao): investigate why we need this test. The LayoutElement definition suggests bbox
    # can't be None and it has to be a Rectangle object that has x1, y1, x2, y2 attributes.
    layout_elem_absent_coordinates = MockSinglePageDocumentLayout()
    for page in layout_elem_absent_coordinates.pages:
        page.elements_array.element_coords[:, :] = None
    elements = pdf.document_to_element_list(layout_elem_absent_coordinates)
    assert elements[0].metadata.coordinates is None


def test_document_to_element_list_filters_coordinates_from_kwargs():
    """Test that coordinates and coordinate_system in kwargs don't cause TypeError.

    When users pass coordinates=True to partition_pdf with hi_res strategy,
    this boolean value could end up in kwargs and conflict with the explicit
    coordinates parameter (which expects tuple data). This test verifies that
    these keys are filtered from kwargs before calling add_element_metadata.
    Regression test for issue #4126.
    """
    doc = MockSinglePageDocumentLayout()
    # This should not raise TypeError even with coordinates=True in kwargs
    elements = pdf.document_to_element_list(doc, coordinates=True, coordinate_system=True)
    assert len(elements) > 0
    # Verify elements still have proper coordinate metadata (not the boolean True)
    for element in elements:
        if element.metadata.coordinates is not None:
            assert isinstance(element.metadata.coordinates, CoordinatesMetadata)


@dataclass
class MockImage:
    width = 640
    height = 480
    format = "JPG"


@pytest.mark.skip(reason="no current layout model supports parent assignment")
def test_document_to_element_list_handles_parent():
    block1 = LayoutElement.from_coords(1, 2, 3, 4, text="block 1", type="NarrativeText")
    block2 = LayoutElement.from_coords(
        1,
        2,
        3,
        4,
        text="block 2",
        parent=block1,
        type="NarrativeText",
    )
    page = PageLayout(
        number=1,
        image=MockImage(),
    )
    page.elements_array = layout.LayoutElements.from_list([block1, block2])
    doc = DocumentLayout.from_pages([page])
    el1, el2 = pdf.document_to_element_list(doc)
    assert el2.metadata.parent_id == el1.id


@pytest.mark.parametrize(
    ("sort_mode", "call_count"),
    [(SORT_MODE_DONT, 0), (SORT_MODE_BASIC, 1), (SORT_MODE_XY_CUT, 1)],
)
def test_document_to_element_list_doesnt_sort_on_sort_method(sort_mode, call_count):
    block1 = LayoutElement.from_coords(1, 2, 3, 4, text="block 1", type="NarrativeText")
    block2 = LayoutElement.from_coords(
        1,
        2,
        3,
        4,
        text="block 2",
        parent=block1,
        type="NarrativeText",
    )
    page = PageLayout(
        number=1,
        image=MockImage(),
    )
    page.elements_array = layout.LayoutElements.from_list([block1, block2])
    doc = DocumentLayout.from_pages([page])
    with mock.patch.object(pdf, "sort_page_elements") as mock_sort_page_elements:
        pdf.document_to_element_list(doc, sortable=True, sort_mode=sort_mode)
    assert mock_sort_page_elements.call_count == call_count


def test_document_to_element_list_sets_category_depth_titles():
    layout_with_hierarchies = MockSinglePageDocumentLayout()
    elements = pdf.document_to_element_list(layout_with_hierarchies)
    assert elements[0].metadata.category_depth == 1
    assert elements[1].metadata.category_depth == 2
    assert elements[2].metadata.category_depth is None
    assert elements[3].metadata.category_depth == 0


@pytest.mark.parametrize("file_mode", ["filename", "rb", "spool"])
@pytest.mark.parametrize(
    "strategy",
    # fast: can't capture the "intentionally left blank page" page
    # others: will ignore the actual blank page
    [
        PartitionStrategy.FAST,
        PartitionStrategy.HI_RES,
        PartitionStrategy.OCR_ONLY,
    ],
)
def test_partition_pdf_with_password(file_mode, strategy):
    filename = example_doc_path("pdf/password.pdf")

    # Test that the partition_pdf function can handle filename
    def _test(result):
        # validate that the result is a non-empty list of dicts
        assert len(result) == 1
        assert result[0].text == "File with password"

    if file_mode == "filename":
        result = pdf.partition_pdf(filename=filename, strategy=strategy, password="password")
        _test(result)
    elif file_mode == "rb":
        with open(filename, "rb") as f:
            result = pdf.partition_pdf(file=f, strategy=strategy, password="password")
            _test(result)
    else:
        with open(filename, "rb") as test_file:
            with SpooledTemporaryFile() as spooled_temp_file:
                spooled_temp_file.write(test_file.read())
                spooled_temp_file.seek(0)
                result = pdf.partition_pdf(
                    file=spooled_temp_file, strategy=strategy, password="password"
                )
                _test(result)


def test_partition_pdf_with_specified_ocr_agents(mock_ocr_get_instance, mocker):
    mocker.patch.object(strategies, "dependency_exists", return_value=True)
    pdf.partition_pdf(
        filename=example_doc_path("pdf/layout-parser-paper-with-table.pdf"),
        strategy=PartitionStrategy.HI_RES,
        infer_table_structure=True,
        ocr_agent=OCR_AGENT_TESSERACT,
        table_ocr_agent=OCR_AGENT_PADDLE,
    )

    # Verify get_instance was called with correct parameters
    assert mock_ocr_get_instance.call_args_list[0][1] == {
        "language": "eng",
        "ocr_agent_module": OCR_AGENT_TESSERACT,
    }
    assert mock_ocr_get_instance.call_args_list[1][1] == {
        "language": "en",
        "ocr_agent_module": OCR_AGENT_PADDLE,
    }


def test_partition_pdf_hi_res_selects_minicpm_ocr_agent(mocker):
    mock_get_instance = mocker.patch.object(
        ocr.OCRAgent, "get_instance", return_value=mocker.MagicMock()
    )

    pdf.partition_pdf(
        filename=example_doc_path("pdf/layout-parser-paper-with-table.pdf"),
        strategy=PartitionStrategy.HI_RES,
        ocr_agent=OCR_AGENT_MINICPM,
    )

    assert mock_get_instance.call_args_list[0][1] == {
        "language": "eng",
        "ocr_agent_module": OCR_AGENT_MINICPM,
    }


def test_reproductible_pdf_loader():
    from glob import glob

    for f in glob(example_doc_path("pdf/layout-parser-paper.pdf")):
        elements_1 = pdf.partition_pdf(
            filename=f,
            strategy=PartitionStrategy.AUTO,
            infer_table_structure=False,
        )
        for _ in range(4):
            elements_2 = pdf.partition_pdf(
                filename=f,
                strategy=PartitionStrategy.AUTO,
                infer_table_structure=False,
            )
            for e1, e2 in zip(elements_1, elements_2):
                assert e1.text == e2.text, f"load two time {f=} return differents results"
            else:
                break


def test_hi_res_groups_rotated_page_text_into_words():
    elements = pdf.partition_pdf(
        filename=example_doc_path("rotated-page-90.pdf"),
        strategy=PartitionStrategy.HI_RES,
    )

    texts = [e.text for e in elements if e.text and len(e.text) > 5]
    assert any("Hello World" in t for t in texts), (
        f"Expected 'Hello World' as grouped text from rotated page, got: {texts[:5]}"
    )

    single_chars = [e.text for e in elements if e.text and len(e.text) == 1]
    assert len(single_chars) == 0, (
        f"Rotated page produced {len(single_chars)} single-char elements: {single_chars[:10]}"
    )


@pytest.mark.parametrize("strategy", [PartitionStrategy.HI_RES, PartitionStrategy.OCR_ONLY])
def test_partition_pdf_or_image_checks_text_presence_without_the_full_pdfminer_pass(strategy):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    with (
        mock.patch.object(pdf, "extractable_elements") as mock_extract,
        mock.patch.object(
            pdf, "pdf_has_extractable_text", wraps=pdf.pdf_has_extractable_text
        ) as mock_check,
        mock.patch.object(pdf, "_partition_pdf_or_image_local", return_value=[]) as mock_local,
        mock.patch.object(pdf, "_partition_pdf_or_image_with_ocr", return_value=[]) as mock_ocr,
    ):
        pdf.partition_pdf_or_image(filename, strategy=strategy)

    mock_extract.assert_not_called()
    mock_check.assert_called_once()
    if strategy == PartitionStrategy.HI_RES:
        assert mock_local.call_args.kwargs["pdf_text_extractable"] is True
    else:
        mock_ocr.assert_called_once()


@pytest.mark.parametrize("strategy", [PartitionStrategy.FAST, PartitionStrategy.AUTO])
def test_partition_pdf_or_image_runs_the_full_pdfminer_pass_when_fast_is_possible(strategy):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    expected = pdf.partition_pdf_or_image(filename, strategy=PartitionStrategy.FAST)

    with (
        mock.patch.object(
            pdf, "extractable_elements", wraps=pdf.extractable_elements
        ) as mock_extract,
        mock.patch.object(pdf, "pdf_has_extractable_text") as mock_check,
    ):
        elements = pdf.partition_pdf_or_image(filename, strategy=strategy)

    mock_extract.assert_called_once()
    mock_check.assert_not_called()

    def as_comparable(elements):
        return [(type(e), e.text, e.metadata.to_dict()) for e in elements]

    assert as_comparable(elements) == as_comparable(expected)


def test_pdf_has_extractable_text_stops_at_the_first_page_with_text():
    filename = example_doc_path("pdf/layout-parser-paper.pdf")
    with mock.patch.object(
        pdf, "_pdfminer_page_elements", wraps=pdf._pdfminer_page_elements
    ) as mock_page:
        assert pdf.pdf_has_extractable_text(filename=filename) is True

    assert mock_page.call_count == 1
    assert len(pdf.extractable_elements(filename=filename)) > 1


def test_pdf_has_extractable_text_finds_text_after_blank_pages(tmp_path):
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=612, height=792)
    writer.append(example_doc_path("pdf/layout-parser-paper-fast.pdf"))
    filename = str(tmp_path / "blank-pages-then-text.pdf")
    writer.write(filename)

    with mock.patch.object(
        pdf, "_pdfminer_page_elements", wraps=pdf._pdfminer_page_elements
    ) as mock_page:
        assert pdf.pdf_has_extractable_text(filename=filename) is True

    assert mock_page.call_count == 4


@pytest.mark.parametrize("n_pages", [0, 2])
def test_pdf_has_extractable_text_is_false_for_a_document_without_text(tmp_path, n_pages):
    writer = PdfWriter()
    for _ in range(n_pages):
        writer.add_blank_page(width=612, height=792)
    filename = str(tmp_path / "blank.pdf")
    writer.write(filename)

    assert _text_extractable_by_full_pass(filename) is False
    assert pdf.pdf_has_extractable_text(filename=filename) is False
    with open(filename, "rb") as f:
        assert pdf.pdf_has_extractable_text(file=f.read()) is False


@pytest.mark.parametrize(
    ("password", "expected"), [(None, None), ("password", True)], ids=["no-password", "password"]
)
def test_pdf_has_extractable_text_on_an_encrypted_pdf(password, expected):
    filename = example_doc_path("pdf/password.pdf")

    def full_pass():
        elements = pdf.extractable_elements(filename=filename, password=password)
        return any(pdf._has_text_element(page) for page in elements)

    if expected is None:
        with pytest.raises(Exception) as full_error:
            full_pass()
        with pytest.raises(type(full_error.value)):
            pdf.pdf_has_extractable_text(filename=filename, password=password)
    else:
        assert full_pass() is expected
        assert pdf.pdf_has_extractable_text(filename=filename, password=password) is expected


def _text_extractable_by_full_pass(filename: str) -> bool:
    elements = pdf.extractable_elements(filename=filename)
    return any(
        isinstance(el, Text) and el.text.strip()
        for page_elements in elements
        for el in page_elements
    )


def _text_extractable_by_presence_check(filename: str) -> bool:
    return pdf.pdf_has_extractable_text(filename=filename)


_LONG_TEXT_PDFS = ("DA-619p.pdf", "pdf2image-memory-error-test-400p.pdf")


@pytest.mark.parametrize(
    ("helper", "extractor"),
    [
        (_text_extractable_by_full_pass, "extractable_elements"),
        (_text_extractable_by_presence_check, "pdf_has_extractable_text"),
    ],
)
def test_text_presence_oracles_propagate_unexpected_errors(helper, extractor):
    with mock.patch.object(pdf, extractor, side_effect=RuntimeError("unexpected parser failure")):
        with pytest.raises(RuntimeError, match="unexpected parser failure"):
            helper("unused.pdf")


@pytest.mark.parametrize(
    "filename",
    sorted(
        str(path)
        for path in Path(example_doc_path("pdf")).glob("*.pdf")
        if path.name not in _LONG_TEXT_PDFS
    ),
    ids=lambda filename: Path(filename).name,
)
def test_pdf_has_extractable_text_agrees_with_the_full_pdfminer_pass(filename):
    if Path(filename).name == "password.pdf":
        # The fixture requires a password; neither path should hide that failure.
        with pytest.raises(PDFPasswordIncorrect):
            _text_extractable_by_full_pass(filename)
        with pytest.raises(PDFPasswordIncorrect):
            _text_extractable_by_presence_check(filename)
        return
    assert _text_extractable_by_presence_check(filename) is _text_extractable_by_full_pass(filename)


@pytest.mark.parametrize("name", _LONG_TEXT_PDFS)
def test_pdf_has_extractable_text_reads_only_the_first_pages_of_a_long_text_pdf(name):
    with mock.patch.object(
        pdf, "_pdfminer_page_elements", wraps=pdf._pdfminer_page_elements
    ) as mock_page:
        assert pdf.pdf_has_extractable_text(filename=example_doc_path(f"pdf/{name}")) is True

    assert 1 <= mock_page.call_count <= 3


def _pdfminer_pages_failing_after_the_first(real_generator):
    def pages(*args, **kwargs):
        page_iter = real_generator(*args, **kwargs)
        yield next(page_iter)
        raise RuntimeError("unreadable page")

    return pages


@pytest.mark.parametrize("from_file", [False, True], ids=["filename", "file"])
def test_partition_pdf_hi_res_skips_the_text_layer_when_its_extraction_fails(caplog, from_file):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    processor = "process_data_with_pdfminer" if from_file else "process_file_with_pdfminer"
    with (
        caplog.at_level(logging.INFO),
        mock.patch.object(
            pdfminer_processing, processor, side_effect=RuntimeError("unreadable page")
        ) as mock_text_layer,
    ):
        if from_file:
            with open(filename, "rb") as f:
                elements = pdf.partition_pdf(file=f, strategy=PartitionStrategy.HI_RES)
        else:
            elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)

    mock_text_layer.assert_called_once()
    assert elements
    assert "PDF text extraction failed, skip text extraction..." in caplog.text


def test_partition_pdf_hi_res_matches_a_failed_full_pass_when_a_later_page_fails():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    failing_pages = mock.patch.object(
        pdf,
        "open_pdfminer_pages_generator",
        _pdfminer_pages_failing_after_the_first(pdf.open_pdfminer_pages_generator),
    )
    failing_text_layer_pages = mock.patch.object(
        pdfminer_processing,
        "open_pdfminer_pages_generator",
        _pdfminer_pages_failing_after_the_first(pdfminer_processing.open_pdfminer_pages_generator),
    )

    with failing_pages:
        assert pdf.pdf_has_extractable_text(filename=filename) is True
        with pytest.raises(RuntimeError, match="unreadable page"):
            _text_extractable_by_full_pass(filename)

    with mock.patch.object(pdf, "pdf_has_extractable_text", return_value=False):
        expected = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)
    with failing_pages, failing_text_layer_pages:
        elements = pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)

    assert [e.to_dict() for e in elements] == [e.to_dict() for e in expected]


@pytest.mark.parametrize(
    ("configured", "expected_agent", "language"),
    [(OCR_AGENT_PADDLE, OCR_AGENT_PADDLE, "en"), ("", OCR_AGENT_TESSERACT, "eng")],
)
@pytest.mark.parametrize("reuses_page_images", [False, True])
def test_partition_pdf_hi_res_defaults_to_env_ocr_agent(
    monkeypatch,
    mock_ocr_get_instance,
    mocker,
    tmp_path,
    reuses_page_images,
    configured,
    expected_agent,
    language,
):
    import numpy as np
    from PIL import Image
    from unstructured_inference.inference.layout import DocumentLayout, PageLayout
    from unstructured_inference.inference.layoutelement import LayoutElements
    from unstructured_inference.models import tables

    from unstructured.documents.elements import ElementType
    from unstructured.partition.pdf_image import ocr as pdf_ocr
    from unstructured.partition.pdf_image import pdf_image_utils

    monkeypatch.setenv("OCR_AGENT", configured)
    monkeypatch.setattr(pdf, "_inference_reuses_page_images", lambda: reuses_page_images)
    monkeypatch.setattr(
        strategies,
        "dependency_exists",
        lambda dep: (
            dep
            in {
                "unstructured_inference",
                "paddle",
                "unstructured_paddleocr",
                "unstructured_pytesseract",
            }
        ),
    )

    img_path = tmp_path / "page1.png"
    Image.new("RGB", (100, 100)).save(img_path)

    page = mock.MagicMock(spec=PageLayout)
    page.elements_array = LayoutElements(
        element_coords=np.array([[0.0, 0.0, 50.0, 50.0]]),
        texts=np.array(["sample"]),
        element_class_ids=np.array([0]),
        element_class_id_map={0: ElementType.NARRATIVE_TEXT},
    )
    page.image_metadata = {"width": 100, "height": 100, "format": "PNG"}
    doc_layout = mock.MagicMock(spec=DocumentLayout)
    doc_layout.pages = [page]

    mocker.patch(
        "unstructured_inference.inference.layout.process_file_with_model",
        return_value=doc_layout,
    )
    mocker.patch(
        "unstructured.partition.pdf_image.pdfminer_processing.process_file_with_pdfminer",
        return_value=([], []),
    )
    mocker.patch(
        "unstructured.partition.pdf_image.pdfminer_processing.merge_inferred_with_extracted_layout",
        return_value=doc_layout,
    )
    mocker.patch.object(pdf_image_utils, "convert_pdf_to_image", return_value=[str(img_path)])
    mocker.patch.object(pdf_ocr, "convert_pdf_to_image", return_value=[str(img_path)])
    mocker.patch.object(tables, "load_agent")
    mocker.patch.object(tables, "tables_agent", mock.MagicMock())

    pdf.partition_pdf(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        strategy=PartitionStrategy.HI_RES,
        infer_table_structure=True,
    )

    assert mock_ocr_get_instance.call_args_list == [
        mocker.call(ocr_agent_module=expected_agent, language=language),
        mocker.call(ocr_agent_module=expected_agent, language=language),
    ]


@pytest.mark.parametrize("table", [False, True])
def test_hi_res_rejects_invalid_agent_before_layout_inference(monkeypatch, mocker, table):
    monkeypatch.setenv("OCR_AGENT", "not_a_qualified_name")
    infer = mocker.patch.object(layout, "process_file_with_model", side_effect=AssertionError)

    with pytest.raises(ValueError, match="whitelisted module"):
        pdf.partition_pdf_or_image(
            filename=example_doc_path("img/layout-parser-paper-fast.jpg"),
            is_image=True,
            strategy=PartitionStrategy.HI_RES,
            ocr_agent=OCR_AGENT_TESSERACT if table else None,
            infer_table_structure=table,
        )
    infer.assert_not_called()


# -- progress reporting (#2351) ---------------------------------------------------------------


def test_partition_pdf_fast_reports_text_progress_per_page():
    from unstructured.partition.utils.progress import STAGE_TEXT, PartitionProgress

    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    events: list[PartitionProgress] = []

    elements = pdf.partition_pdf(
        filename=filename, strategy=PartitionStrategy.FAST, progress_callback=events.append
    )

    page_count = len({el.metadata.page_number for el in elements})
    assert len(events) == page_count
    assert {event.stage for event in events} == {STAGE_TEXT}
    assert [event.pages_done for event in events] == list(range(1, page_count + 1))
    assert {event.total_pages for event in events} == {page_count}


def test_partition_pdf_fast_reports_text_progress_from_file_object():
    from unstructured.partition.utils.progress import STAGE_TEXT

    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    events = []

    with open(filename, "rb") as f:
        pdf.partition_pdf(file=f, strategy=PartitionStrategy.FAST, progress_callback=events.append)

    assert events
    assert events[-1].stage == STAGE_TEXT
    assert events[-1].pages_done == events[-1].total_pages == len(events)


def test_partition_pdf_does_not_count_pages_unless_progress_is_requested():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")

    with mock.patch.object(pdf, "_count_pdf_pages_for_progress") as count_pages:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.FAST)

    count_pages.assert_not_called()


def test_partition_pdf_progress_survives_an_unreadable_page_count():
    from unstructured.partition.utils.progress import STAGE_TEXT

    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    events = []

    with mock.patch.object(pdf, "_get_pdf_page_number", side_effect=RuntimeError("no count")):
        pdf.partition_pdf(
            filename=filename, strategy=PartitionStrategy.FAST, progress_callback=events.append
        )

    assert events
    assert {(event.stage, event.total_pages) for event in events} == {(STAGE_TEXT, None)}


def test_partition_pdf_hi_res_forwards_progress_arguments_to_ocr():
    filename = example_doc_path("pdf/DA-1p.pdf")
    callback = mock.MagicMock()

    with mock.patch.object(ocr, "process_file_with_ocr", mock.MagicMock()) as mock_process:
        pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.HI_RES,
            progress_callback=callback,
            show_progress=True,
        )

    assert mock_process.call_args[1]["progress_callback"] is callback
    assert mock_process.call_args[1]["show_progress"] is True


def test_partition_pdf_hi_res_progress_is_off_by_default():
    filename = example_doc_path("pdf/DA-1p.pdf")

    with mock.patch.object(ocr, "process_file_with_ocr", mock.MagicMock()) as mock_process:
        pdf.partition_pdf(filename=filename, strategy=PartitionStrategy.HI_RES)

    assert mock_process.call_args[1]["progress_callback"] is None
    assert mock_process.call_args[1]["show_progress"] is False


def test_partition_pdf_ocr_only_reports_ocr_progress_per_page():
    from unstructured.partition.pdf_image import pdf_image_utils
    from unstructured.partition.utils.progress import STAGE_OCR

    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    events = []
    fake_pages = [Image.new("RGB", (10, 10)) for _ in range(2)]

    with (
        mock.patch.object(pdf_image_utils, "convert_pdf_to_images", return_value=iter(fake_pages)),
        mock.patch.object(pdf, "_partition_pdf_or_image_with_ocr_from_image", return_value=[]),
    ):
        pdf.partition_pdf(
            filename=filename,
            strategy=PartitionStrategy.OCR_ONLY,
            progress_callback=events.append,
        )

    assert [(event.stage, event.pages_done, event.total_pages) for event in events] == [
        (STAGE_OCR, 1, 2),
        (STAGE_OCR, 2, 2),
    ]


def test_partition_image_ocr_only_reports_one_ocr_page():
    from unstructured.partition.image import partition_image
    from unstructured.partition.utils.progress import STAGE_OCR

    filename = example_doc_path("img/layout-parser-paper-fast.jpg")
    events = []

    with mock.patch.object(pdf, "_partition_pdf_or_image_with_ocr_from_image", return_value=[]):
        partition_image(
            filename=filename,
            strategy=PartitionStrategy.OCR_ONLY,
            progress_callback=events.append,
        )

    assert [(event.stage, event.pages_done, event.total_pages) for event in events] == [
        (STAGE_OCR, 1, 1)
    ]


def test_partition_pdf_show_progress_draws_a_bar_per_stage():
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    bar = mock.MagicMock()

    with mock.patch("tqdm.auto.tqdm", return_value=bar) as tqdm_cls:
        elements = pdf.partition_pdf(
            filename=filename, strategy=PartitionStrategy.FAST, show_progress=True
        )

    page_count = len({el.metadata.page_number for el in elements})
    tqdm_cls.assert_called_once()
    assert tqdm_cls.call_args.kwargs["total"] == page_count
    assert bar.update.call_count == page_count
    bar.close.assert_called_once_with()


@pytest.mark.parametrize("strategy", [PartitionStrategy.FAST, PartitionStrategy.AUTO])
@pytest.mark.parametrize("failure_page", [2, 3])
def test_progress_callback_failure_preserves_all_extracted_text(strategy, failure_page, tmp_path):
    source = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    filename = tmp_path / "three-pages.pdf"
    writer = PdfWriter()
    writer.append(source)
    writer.add_page(PdfReader(source).pages[0])
    writer.write(filename)
    expected = pdf.partition_pdf(filename=filename, strategy=strategy)
    seen = []

    def callback(event):
        seen.append(event.pages_done)
        if event.pages_done == failure_page:
            raise RuntimeError("reporting sink full")

    actual = pdf.partition_pdf(filename=filename, strategy=strategy, progress_callback=callback)
    assert [element.text for element in actual] == [element.text for element in expected]
    assert len(seen) == failure_page


@pytest.mark.parametrize("operation", ["update", "close"])
@pytest.mark.parametrize("strategy", [PartitionStrategy.FAST, PartitionStrategy.AUTO])
def test_progress_bar_failure_preserves_all_extracted_text(operation, strategy):
    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    expected = pdf.partition_pdf(filename=filename, strategy=strategy)
    bar = mock.MagicMock()
    getattr(bar, operation).side_effect = RuntimeError("reporting sink full")
    with mock.patch("tqdm.auto.tqdm", return_value=bar):
        actual = pdf.partition_pdf(filename=filename, strategy=strategy, show_progress=True)
    assert [element.text for element in actual] == [element.text for element in expected]


@pytest.mark.parametrize("failure_page", [2, 3])
def test_ocr_progress_failure_does_not_abort_remaining_pages(failure_page):
    from unstructured.partition.pdf_image import pdf_image_utils

    filename = example_doc_path("pdf/layout-parser-paper-fast.pdf")
    pages = [Image.new("RGB", (10, 10)) for _ in range(3)]

    def callback(event):
        if event.pages_done == failure_page:
            raise RuntimeError("reporting sink full")

    with (
        mock.patch.object(pdf_image_utils, "convert_pdf_to_images", return_value=iter(pages)),
        mock.patch.object(
            pdf, "_partition_pdf_or_image_with_ocr_from_image", return_value=[]
        ) as process,
    ):
        pdf.partition_pdf(
            filename=filename, strategy=PartitionStrategy.OCR_ONLY, progress_callback=callback
        )
    assert process.call_count == 3
