import time
from typing import Optional
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pikepdf
import pytest
import unstructured_pytesseract
from lxml import etree
from PIL import Image, UnidentifiedImageError
from pypdfium2 import PdfiumError
from unstructured_inference.inference.elements import EmbeddedTextRegion, TextRegion, TextRegions
from unstructured_inference.inference.layout import DocumentLayout, PageLayout
from unstructured_inference.inference.layoutelement import (
    LayoutElement,
    LayoutElements,
)

from test_unstructured.unit_utils import example_doc_path
from unstructured.documents.elements import ElementType
from unstructured.partition.image import partition_image
from unstructured.partition.pdf import partition_pdf
from unstructured.partition.pdf_image import ocr
from unstructured.partition.pdf_image.pdf_image_utils import (
    convert_pdf_to_images,
    pad_element_bboxes,
)
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import (
    OCR_AGENT_PADDLE,
    OCR_AGENT_TESSERACT,
    SORT_MODE_DONT,
    SORT_MODE_XY_CUT,
    OCRMode,
    Source,
)
from unstructured.partition.utils.ocr_models.google_vision_ocr import OCRAgentGoogleVision
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent
from unstructured.partition.utils.ocr_models.paddle_ocr import OCRAgentPaddle
from unstructured.partition.utils.ocr_models.tesseract_ocr import (
    OCRAgentTesseract,
    zoom_image,
)


@pytest.mark.parametrize(
    ("is_image", "expected_error"),
    [
        (True, UnidentifiedImageError),
        (False, PdfiumError),
    ],
)
def test_process_data_with_ocr_invalid_file(is_image, expected_error):
    invalid_data = b"i am not a valid file"
    with pytest.raises(expected_error):
        _ = ocr.process_data_with_ocr(
            data=invalid_data,
            is_image=is_image,
            out_layout=DocumentLayout(),
            extracted_layout=[],
        )


@pytest.mark.parametrize("is_image", [True, False])
def test_process_file_with_ocr_invalid_filename(is_image):
    invalid_filename = "i am not a valid file name"
    with pytest.raises(FileNotFoundError):
        _ = ocr.process_file_with_ocr(
            filename=invalid_filename,
            is_image=is_image,
            out_layout=DocumentLayout(),
            extracted_layout=[],
        )


def test_supplement_page_layout_with_ocr_invalid_ocr():
    with pytest.raises(ValueError):
        _ = ocr.supplement_page_layout_with_ocr(
            page_layout=None, image=None, ocr_agent="invliad_ocr"
        )


def test_tesseract_individual_blocks_only_recognizes_empty_text():
    image = Image.new("RGB", (40, 20))
    page = PageLayout(number=1, image=image)
    page.elements_array = LayoutElements(
        element_coords=np.array([[0, 0, 20, 20], [20, 0, 40, 20]]),
        texts=np.array(["(cid:42)", ""], dtype=object),
    )

    with patch.object(OCRAgentTesseract, "get_text_from_image", return_value="word") as recognize:
        ocr.supplement_page_layout_with_ocr(page, image, ocr_mode="individual_blocks")

    recognize.assert_called_once()
    assert page.elements_array.texts.tolist() == ["(cid:42)", "word"]


def test_get_ocr_layout_from_image_tesseract(monkeypatch):
    monkeypatch.setattr(
        OCRAgentTesseract,
        "image_to_data_with_character_confidence_filter",
        lambda *args, **kwargs: pd.DataFrame(
            {
                "left": [10, 20, 30, 0],
                "top": [5, 15, 25, 0],
                "width": [15, 25, 35, 0],
                "height": [10, 20, 30, 0],
                "text": ["Hello", "World", "!", ""],
            },
        ),
    )

    image = Image.new("RGB", (100, 100))

    ocr_agent = OCRAgentTesseract()
    ocr_layout = ocr_agent.get_layout_from_image(image)

    expected_layout = TextRegions(
        element_coords=np.array([[10.0, 5, 25, 15], [20, 15, 45, 35], [30, 25, 65, 55]]),
        texts=np.array(["Hello", "World", "!"]),
        sources=np.array([Source.OCR_TESSERACT] * 3),
    )

    assert ocr_layout.texts.tolist() == expected_layout.texts.tolist()
    np.testing.assert_array_equal(ocr_layout.element_coords, expected_layout.element_coords)
    np.testing.assert_array_equal(ocr_layout.sources, expected_layout.sources)


def mock_ocr(*args, **kwargs):
    return [
        [
            (
                [(10, 5), (25, 5), (25, 15), (10, 15)],
                ["Hello"],
            ),
        ],
        [
            (
                [(20, 15), (45, 15), (45, 35), (20, 35)],
                ["World"],
            ),
        ],
        [
            (
                [(30, 25), (65, 25), (65, 55), (30, 55)],
                ["!"],
            ),
        ],
        [
            (
                [(0, 0), (0, 0), (0, 0), (0, 0)],
                [""],
            ),
        ],
    ]


def monkeypatch_load_agent(*args):
    class MockAgent:
        def __init__(self):
            self.ocr = mock_ocr

    return MockAgent()


def test_get_ocr_layout_from_image_paddle(monkeypatch):
    monkeypatch.setattr(
        OCRAgentPaddle,
        "load_agent",
        monkeypatch_load_agent,
    )

    image = Image.new("RGB", (100, 100))

    ocr_layout = OCRAgentPaddle().get_layout_from_image(image)

    expected_layout = TextRegions(
        element_coords=np.array([[10.0, 5, 25, 15], [20, 15, 45, 35], [30, 25, 65, 55]]),
        texts=np.array(["Hello", "World", "!"]),
        sources=np.array([Source.OCR_PADDLE] * 3),
    )

    assert ocr_layout.texts.tolist() == expected_layout.texts.tolist()
    np.testing.assert_array_equal(ocr_layout.element_coords, expected_layout.element_coords)
    np.testing.assert_array_equal(ocr_layout.sources, expected_layout.sources)


def test_paddle_maps_recognized_regions_to_uncategorized_text(monkeypatch):
    monkeypatch.setattr(OCRAgentPaddle, "load_agent", monkeypatch_load_agent)

    layout = OCRAgentPaddle().get_layout_elements_from_image(Image.new("RGB", (100, 100)))

    assert [region.type for region in layout.as_list()] == [ElementType.UNCATEGORIZED_TEXT] * 3


@pytest.fixture()
def paddle_recognizer(monkeypatch):
    recognizer = MagicMock()
    monkeypatch.setenv("OCR_AGENT", OCR_AGENT_PADDLE)
    monkeypatch.setattr(OCRAgentPaddle, "load_agent", lambda self, language: recognizer)
    OCRAgent.get_instance.cache_clear()
    yield recognizer
    OCRAgent.get_instance.cache_clear()


@pytest.mark.parametrize(
    ("include_page_breaks", "sort_mode"),
    [(False, SORT_MODE_XY_CUT), (True, SORT_MODE_XY_CUT), (True, SORT_MODE_DONT)],
)
def test_partition_image_ocr_only_with_paddle(
    tmp_path, paddle_recognizer, include_page_breaks, sort_mode
):
    filename = tmp_path / "page.png"
    Image.new("RGB", (32, 40)).save(filename)
    lower = ([(2, 23), (24, 23), (24, 33), (2, 33)], ("lower@example.org", 0.99))
    upper = ([(2, 3), (24, 3), (24, 13), (2, 13)], ("ocr@example.org", 0.99))
    paddle_recognizer.ocr.side_effect = [[[lower, upper]], [None]]
    options = {
        "filename": str(filename),
        "strategy": "ocr_only",
        "languages": ["eng"],
        "include_page_breaks": include_page_breaks,
        "sort_mode": sort_mode,
    }

    populated = partition_image(**options)
    blank = partition_image(**options)

    marker = [(ElementType.PAGE_BREAK, "")] if include_page_breaks else []
    assert [(el.category, el.text) for el in populated] == [
        (ElementType.EMAIL_ADDRESS, "lower@example.org"),
        (ElementType.EMAIL_ADDRESS, "ocr@example.org"),
        *marker,
    ]
    assert populated[1].metadata.coordinates.points == ((2, 3), (2, 13), (24, 13), (24, 3))
    assert [(el.category, el.text) for el in blank] == marker
    assert paddle_recognizer.ocr.call_count == 2


def test_partition_pdf_ocr_only_with_paddle_keeps_blank_page_boundaries(
    tmp_path, paddle_recognizer
):
    filename = tmp_path / "pages.pdf"
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page(page_size=(32, 20))
        pdf.save(filename)
    box = [(2, 3), (24, 3), (24, 13), (2, 13)]
    pages = [[[(box, ("first@example.org", 0.99))]], [None], [[(box, ("last@example.org", 0.99))]]]
    paddle_recognizer.ocr.side_effect = pages * 2

    plain = partition_pdf(filename=str(filename), strategy="ocr_only", languages=["eng"])
    marked = partition_pdf(
        filename=str(filename), strategy="ocr_only", languages=["eng"], include_page_breaks=True
    )

    assert [(el.text, el.metadata.page_number) for el in plain] == [
        ("first@example.org", 1),
        ("last@example.org", 3),
    ]
    assert [el.category for el in marked] == [
        ElementType.EMAIL_ADDRESS,
        ElementType.PAGE_BREAK,
        ElementType.PAGE_BREAK,
        ElementType.EMAIL_ADDRESS,
        ElementType.PAGE_BREAK,
    ]
    assert [marked[0].to_dict(), marked[3].to_dict()] == [el.to_dict() for el in plain]


def test_get_ocr_text_from_image_tesseract(monkeypatch):
    monkeypatch.setattr(
        unstructured_pytesseract,
        "image_to_string",
        lambda *args, **kwargs: "Hello World",
    )
    image = Image.new("RGB", (100, 100))

    ocr_agent = OCRAgentTesseract()
    ocr_text = ocr_agent.get_text_from_image(image)

    assert ocr_text == "Hello World"


def test_get_ocr_text_from_image_paddle(monkeypatch):
    monkeypatch.setattr(
        OCRAgentPaddle,
        "load_agent",
        monkeypatch_load_agent,
    )

    image = Image.new("RGB", (100, 100))

    ocr_agent = OCRAgentPaddle()
    ocr_text = ocr_agent.get_text_from_image(image)

    assert ocr_text == "Hello\n\nWorld\n\n!"


@pytest.fixture()
def google_vision_text_annotation():
    from google.cloud.vision import (
        Block,
        BoundingPoly,
        Page,
        Paragraph,
        Symbol,
        TextAnnotation,
        Vertex,
        Word,
    )

    breaks = TextAnnotation.DetectedBreak.BreakType
    symbols_hello = [Symbol(text=c) for c in "Hello"] + [
        Symbol(
            property=TextAnnotation.TextProperty(
                detected_break=TextAnnotation.DetectedBreak(type_=breaks.SPACE)
            )
        )
    ]
    symbols_world = [Symbol(text=c) for c in "World!"] + [
        Symbol(
            property=TextAnnotation.TextProperty(
                detected_break=TextAnnotation.DetectedBreak(type_=breaks.LINE_BREAK)
            )
        )
    ]
    words = [Word(symbols=symbols_hello), Word(symbols=symbols_world)]
    bounding_box = BoundingPoly(
        vertices=[Vertex(x=0, y=0), Vertex(x=0, y=10), Vertex(x=10, y=10), Vertex(x=10, y=0)]
    )
    paragraphs = [Paragraph(words=words, bounding_box=bounding_box)]
    blocks = [Block(paragraphs=paragraphs)]
    pages = [Page(blocks=blocks)]
    return TextAnnotation(text="Hello World!", pages=pages)


@pytest.fixture()
def google_vision_client(google_vision_text_annotation):
    from google.cloud.vision import AnnotateImageResponse

    class FakeGoogleVisionClient:
        def document_text_detection(self, image, image_context):
            return AnnotateImageResponse(full_text_annotation=google_vision_text_annotation)

    class OCRAgentFakeGoogleVision(OCRAgentGoogleVision):
        def __init__(self, language: Optional[str] = None):
            self.client = FakeGoogleVisionClient()
            self.language = language

    return OCRAgentFakeGoogleVision()


def test_get_ocr_from_image_google_vision(google_vision_client):
    image = Image.new("RGB", (100, 100))

    ocr_agent = google_vision_client
    ocr_text = ocr_agent.get_text_from_image(image)

    assert ocr_text == "Hello World!"


def test_get_layout_from_image_google_vision(google_vision_client):
    image = Image.new("RGB", (100, 100))

    ocr_agent = google_vision_client
    regions = ocr_agent.get_layout_from_image(image)
    assert len(regions) == 1
    assert regions.texts[0] == "Hello World!"
    assert all(source == Source.OCR_GOOGLEVISION for source in regions.sources)
    assert regions.x1[0] == 0
    assert regions.y1[0] == 0
    assert regions.x2[0] == 10
    assert regions.y2[0] == 10


def test_get_layout_elements_from_image_google_vision(google_vision_client):
    image = Image.new("RGB", (100, 100))

    ocr_agent = google_vision_client
    layout_elements = ocr_agent.get_layout_elements_from_image(image)
    assert len(layout_elements) == 1


@pytest.fixture()
def mock_ocr_regions():
    return TextRegions.from_list(
        [
            EmbeddedTextRegion.from_coords(10, 10, 90, 90, text="0", source=None),
            EmbeddedTextRegion.from_coords(200, 200, 300, 300, text="1", source=None),
            EmbeddedTextRegion.from_coords(500, 320, 600, 350, text="3", source=None),
        ]
    )


@pytest.fixture()
def mock_out_layout(mock_embedded_text_regions):
    return LayoutElements.from_list(
        [
            LayoutElement(
                text="",
                source=None,
                type="Text",
                bbox=r.bbox,
            )
            for r in mock_embedded_text_regions
        ]
    )


def test_aggregate_ocr_text_by_block():
    expected = "A Unified Toolkit"
    ocr_layout = [
        TextRegion.from_coords(0, 0, 20, 20, "A"),
        TextRegion.from_coords(50, 50, 150, 150, "Unified"),
        TextRegion.from_coords(150, 150, 300, 250, "Toolkit"),
        TextRegion.from_coords(200, 250, 300, 350, "Deep"),
    ]
    region = TextRegion.from_coords(0, 0, 250, 350, "")

    text = ocr.aggregate_ocr_text_by_block(ocr_layout, region, 0.5)
    assert text == expected


@pytest.mark.parametrize("zoom", [1, 0.1, 5, -1, 0])
def test_zoom_image(zoom):
    image = Image.new("RGB", (100, 100))
    width, height = image.size
    new_image = zoom_image(image, zoom)
    new_w, new_h = new_image.size
    if zoom <= 0:
        zoom = 1
    assert new_w == np.round(width * zoom, 0)
    assert new_h == np.round(height * zoom, 0)


@pytest.fixture()
def mock_layout(mock_embedded_text_regions):
    return LayoutElements.from_list(
        [
            LayoutElement(text=r.text, type=ElementType.UNCATEGORIZED_TEXT, bbox=r.bbox)
            for r in mock_embedded_text_regions
        ]
    )


def test_supplement_layout_with_ocr_elements(mock_layout, mock_ocr_regions):
    ocr_elements = [
        LayoutElement(text=r.text, source=None, type=ElementType.UNCATEGORIZED_TEXT, bbox=r.bbox)
        for r in mock_ocr_regions.as_list()
    ]

    final_layout = ocr.supplement_layout_with_ocr_elements(mock_layout, mock_ocr_regions).as_list()

    # Check if the final layout contains the original layout elements
    for element in mock_layout.as_list():
        assert element in final_layout

    # Check if the final layout contains the OCR-derived elements
    assert any(ocr_element in final_layout for ocr_element in ocr_elements)

    # Check if the OCR-derived elements that are subregions of layout elements are removed
    for element in mock_layout.as_list():
        for ocr_element in ocr_elements:
            if ocr_element.bbox.is_almost_subregion_of(
                element.bbox,
                env_config.OCR_LAYOUT_SUBREGION_THRESHOLD,
            ):
                assert ocr_element not in final_layout


def test_merge_out_layout_with_ocr_layout(mock_out_layout, mock_ocr_regions):
    ocr_elements = [
        LayoutElement(text=r.text, source=None, type=ElementType.UNCATEGORIZED_TEXT, bbox=r.bbox)
        for r in mock_ocr_regions.as_list()
    ]
    input_layout_elements = mock_out_layout.as_list()

    final_layout = ocr.merge_out_layout_with_ocr_layout(
        mock_out_layout,
        mock_ocr_regions,
    ).as_list()

    # Check if the out layout's text attribute is updated with aggregated OCR text
    assert final_layout[0].text == mock_ocr_regions.texts[2]

    # Check if the final layout contains both original elements and OCR-derived elements
    # The first element's text is modified by the ocr regions so it won't be the same as the input
    assert all(element in final_layout for element in input_layout_elements[1:])
    assert final_layout[0].bbox == input_layout_elements[0].bbox
    assert any(element in final_layout for element in ocr_elements)


@pytest.mark.parametrize(
    ("padding", "expected_bbox"),
    [
        (5, (5, 15, 35, 45)),
        (-3, (13, 23, 27, 37)),
        (2.5, (7.5, 17.5, 32.5, 42.5)),
        (-1.5, (11.5, 21.5, 28.5, 38.5)),
    ],
)
def test_pad_element_bboxes(padding, expected_bbox):
    element = LayoutElement.from_coords(
        x1=10,
        y1=20,
        x2=30,
        y2=40,
        text="",
        source=None,
        type=ElementType.UNCATEGORIZED_TEXT,
    )
    expected_original_element_bbox = (10, 20, 30, 40)

    padded_element = pad_element_bboxes(element, padding)

    padded_element_bbox = (
        padded_element.bbox.x1,
        padded_element.bbox.y1,
        padded_element.bbox.x2,
        padded_element.bbox.y2,
    )
    assert padded_element_bbox == expected_bbox

    # make sure the original element has not changed
    original_element_bbox = (element.bbox.x1, element.bbox.y1, element.bbox.x2, element.bbox.y2)
    assert original_element_bbox == expected_original_element_bbox


@pytest.fixture()
def table_element():
    table = LayoutElement.from_coords(x1=10, y1=20, x2=50, y2=70, text="I am a table", type="Table")
    return table


@pytest.fixture()
def mock_ocr_layout():
    return TextRegions.from_list(
        [
            TextRegion.from_coords(x1=15, y1=25, x2=35, y2=45, text="Token1"),
            TextRegion.from_coords(x1=40, y1=30, x2=45, y2=50, text="Token2"),
        ]
    )


def test_supplement_element_with_table_extraction():
    from unstructured_inference.models import tables

    tables.load_agent()

    image = next(convert_pdf_to_images(example_doc_path("pdf/single_table.pdf")))
    elements = LayoutElements(
        element_coords=np.array([[215.00109863, 731.89996338, 1470.07739258, 972.83129883]]),
        texts=np.array(["foo"]),
        sources=np.array(["yolox_sg"]),
        element_class_ids=np.array([0]),
        element_class_id_map={0: "Table"},
    )
    supplemented = ocr.supplement_element_with_table_extraction(
        elements=elements,
        image=image,
        tables_agent=tables.tables_agent,
        ocr_agent=ocr.OCRAgent.get_agent(language="eng"),
    )
    assert supplemented.text_as_html[0].startswith("<table>")


TABLE_HTML = (
    "<table>"
    "<tr><td>Item</td><td>2022</td><td>2021</td></tr>"
    "<tr><td>Revenue</td><td>100</td><td>90</td></tr>"
    "<tr><td>Costs</td><td>40</td><td>35</td></tr>"
    "</table>"
)


def test_table_text_in_row_order_reads_column_ordered_text_by_rows():
    text = "Item Revenue Costs 2022 100 40 2021 90 35"

    row_text = ocr.table_text_in_row_order(text, TABLE_HTML)

    assert row_text == "Item 2022 2021 Revenue 100 90 Costs 40 35"


def test_table_text_in_row_order_joins_cells_and_rows_with_single_spaces():
    html = (
        "<table><tr><td>Name</td><td></td><td>Amount  due</td></tr>"
        "<tr><td>Alpha</td><td>x</td><td>10</td></tr></table>"
    )
    text = "Name Alpha x Amount due 10"

    assert ocr.table_text_in_row_order(text, html) == "Name Amount due Alpha x 10"


# -- cell text that differs from TABLE_HTML only in punctuation and case, so it holds the same
# -- words and only their order decides whether it replaces the element text
TABLE_HTML_WITH_OCR_PUNCTUATION = TABLE_HTML.replace("Item", "ITEM").replace("90", "90.")


@pytest.mark.parametrize(
    "text",
    [
        "Item 2022 2021 Revenue 100 90 Costs 40 35",
        "Item 2022 2021 Revenue 100 90 Costs 35 40",
        "2022 Item 2021 Revenue 100 90 Costs 40 35",
    ],
)
def test_table_text_in_row_order_keeps_text_already_in_row_order(text):
    cells_text = "ITEM 2022 2021 Revenue 100 90. Costs 40 35"
    assert sorted(ocr._words(text)) == sorted(ocr._words(cells_text))

    assert ocr.table_text_in_row_order(text, TABLE_HTML_WITH_OCR_PUNCTUATION) == text


def test_table_text_in_row_order_keeps_text_when_cells_miss_words():
    text = "Item Revenue Costs Taxes 2022 100 40 5 2021 90 35 4"

    assert ocr.table_text_in_row_order(text, TABLE_HTML) == text


@pytest.mark.parametrize("text", ["", " ", None])
def test_table_text_in_row_order_keeps_text_without_words(text):
    assert ocr.table_text_in_row_order(text, TABLE_HTML) == text


def test_table_text_in_row_order_keeps_text_when_html_has_no_table():
    text = "Item Revenue Costs 2022 100 40 2021 90 35"

    assert ocr.table_text_in_row_order(text, "<div>Item 2022 2021</div>") == text


def test_table_text_in_row_order_min_word_coverage_is_configurable(monkeypatch):
    text = "Item Revenue Costs 2022 100 40 2021 90 35"
    assert ocr.table_text_in_row_order(text, TABLE_HTML) != text

    monkeypatch.setenv("TABLE_TEXT_MIN_WORD_COVERAGE", "1.01")

    assert ocr.table_text_in_row_order(text, TABLE_HTML) == text


@pytest.mark.parametrize(
    ("text", "max_order_similarity"),
    [
        # -- one pair of words swapped: order similarity 8/9
        ("Item 2022 2021 Revenue 100 90 Costs 35 40", "0.95"),
        # -- same words in the same order: order similarity 1.0
        ("Item 2022 2021 Revenue 100 90 Costs 40 35", "1.01"),
    ],
)
def test_table_text_in_row_order_max_order_similarity_is_configurable(
    monkeypatch, text, max_order_similarity
):
    assert ocr.table_text_in_row_order(text, TABLE_HTML_WITH_OCR_PUNCTUATION) == text

    monkeypatch.setenv("TABLE_TEXT_MAX_ORDER_SIMILARITY", max_order_similarity)

    assert (
        ocr.table_text_in_row_order(text, TABLE_HTML_WITH_OCR_PUNCTUATION)
        == "ITEM 2022 2021 Revenue 100 90. Costs 40 35"
    )


def _grid_html(rows: list[list[str]]) -> str:
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table>{body}</table>"


def test_table_text_in_row_order_is_fast_on_large_repetitive_tables():
    # -- 50 x 50 cells of "0.0" are 5,000 words "0" on each side; one cell has an OCR error so
    # -- the word sequences differ and the full order comparison runs
    rows = [["0.0"] * 50 for _ in range(50)]
    text = " ".join(" ".join(row) for row in rows)
    rows[25][25] = "0.O"
    html = _grid_html(rows)

    start = time.perf_counter()
    result = ocr.table_text_in_row_order(text, html)
    elapsed = time.perf_counter() - start

    assert result == text
    assert elapsed < 0.5


def test_table_text_in_row_order_is_fast_on_large_column_ordered_tables():
    rows = [[f"r{r}c{c}" for c in range(50)] for r in range(100)]
    text = " ".join(rows[r][c] for c in range(50) for r in range(100))
    html = _grid_html(rows)

    start = time.perf_counter()
    result = ocr.table_text_in_row_order(text, html)
    elapsed = time.perf_counter() - start

    assert result == " ".join(" ".join(row) for row in rows)
    assert elapsed < 0.5


def test_table_text_in_row_order_keeps_text_of_tables_too_long_to_compare(monkeypatch):
    monkeypatch.setattr(ocr, "_MAX_ORDER_COMPARISON_WORDS", 8)
    word_order_similarity = MagicMock(side_effect=AssertionError("order comparison ran"))
    monkeypatch.setattr(ocr, "_word_order_similarity", word_order_similarity)
    column_ordered_text = "Item Revenue Costs 2022 100 40 2021 90 35"
    row_ordered_text = "Item 2022 2021 Revenue 100 90 Costs 40 35"

    assert ocr.table_text_in_row_order(column_ordered_text, TABLE_HTML) == column_ordered_text
    assert (
        ocr.table_text_in_row_order(row_ordered_text, TABLE_HTML_WITH_OCR_PUNCTUATION)
        == row_ordered_text
    )
    word_order_similarity.assert_not_called()


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("", "", 1.0),
        ("a", "", 0.0),
        ("a b c", "a b c", 1.0),
        ("a b c", "c b a", 2 / 6),
        ("a b a b", "b a b a", 6 / 8),
        ("a b c d", "a x c d", 6 / 8),
        ("label 1 2 other 3 4", "label other 1 3 2 4", 8 / 12),
        ("0 0 0 0 0", "0 0 0 0 0 0", 10 / 11),
    ],
)
def test_word_order_similarity(a, b, expected):
    assert ocr._word_order_similarity(a.split(), b.split()) == pytest.approx(expected)


def test_supplement_element_with_table_extraction_sets_row_ordered_text():
    cells = [
        {"row_nums": [r], "column_nums": [c], "cell text": t, "column header": r == 0}
        for r, row in enumerate([["Item", "2022", "2021"], ["Revenue", "100", "90"]])
        for c, t in enumerate(row)
    ]
    tables_agent = MagicMock()
    tables_agent.predict.return_value = cells
    elements = LayoutElements(
        element_coords=np.array([[0.0, 0.0, 10.0, 10.0], [0.0, 20.0, 10.0, 30.0]]),
        texts=np.array(["Item Revenue 2022 100 2021 90", "a caption"]),
        element_class_ids=np.array([0, 1]),
        element_class_id_map={0: "Table", 1: "Text"},
    )

    with patch.object(ocr, "get_table_tokens", return_value=[]):
        supplemented = ocr.supplement_element_with_table_extraction(
            elements=elements,
            image=Image.new("RGB", (20, 40)),
            tables_agent=tables_agent,
            ocr_agent=MagicMock(),
        )

    assert supplemented.texts.tolist() == ["Item 2022 2021 Revenue 100 90", "a caption"]


def test_get_table_tokens(mock_ocr_layout):
    with patch.object(OCRAgentTesseract, "get_layout_from_image", return_value=mock_ocr_layout):
        ocr_agent = OCRAgent.get_agent(language="eng")
        table_tokens = ocr.get_table_tokens(table_element_image=None, ocr_agent=ocr_agent)
        expected_tokens = [
            {
                "bbox": [15, 25, 35, 45],
                "text": "Token1",
                "span_num": 0,
                "line_num": 0,
                "block_num": 0,
            },
            {
                "bbox": [40, 30, 45, 50],
                "text": "Token2",
                "span_num": 1,
                "line_num": 0,
                "block_num": 0,
            },
        ]

        assert table_tokens == expected_tokens


def test_auto_zoom_not_exceed_tesseract_limit(monkeypatch):
    monkeypatch.setenv("TESSERACT_MIN_TEXT_HEIGHT", "1000")
    monkeypatch.setenv("TESSERACT_OPTIMUM_TEXT_HEIGHT", "100000")
    monkeypatch.setattr(
        OCRAgentTesseract,
        "image_to_data_with_character_confidence_filter",
        lambda *args, **kwargs: pd.DataFrame(
            {
                "left": [10, 20, 30, 0],
                "top": [5, 15, 25, 0],
                "width": [15, 25, 35, 0],
                "height": [10, 20, 30, 0],
                "text": ["Hello", "World", "!", ""],
            },
        ),
    )

    image = Image.new("RGB", (1000, 1000))
    ocr_agent = OCRAgentTesseract()
    # tests that the code can run instead of oom and OCR results make sense
    assert ocr_agent.get_layout_from_image(image).texts.tolist() == [
        "Hello",
        "World",
        "!",
    ]


def test_merge_out_layout_with_cid_code(mock_out_layout, mock_ocr_regions):
    # the code should ignore this invalid text and use ocr region's text
    mock_out_layout.texts = mock_out_layout.texts.astype(object)
    mock_out_layout.texts[0] = "(cid:10)(cid:5)?"
    ocr_elements = [
        LayoutElement(text=r.text, source=None, type=ElementType.UNCATEGORIZED_TEXT, bbox=r.bbox)
        for r in mock_ocr_regions.as_list()
    ]
    input_layout_elements = mock_out_layout.as_list()

    # TODO (yao): refactor the tests to check the array data structure directly instead of
    # converting them into lists first (this includes other tests in this file)
    final_layout = ocr.merge_out_layout_with_ocr_layout(mock_out_layout, mock_ocr_regions).as_list()

    # Check if the out layout's text attribute is updated with aggregated OCR text
    assert final_layout[0].text == mock_ocr_regions.texts[2]

    # Check if the final layout contains both original elements and OCR-derived elements
    assert all(element in final_layout for element in input_layout_elements[1:])
    assert any(element in final_layout for element in ocr_elements)


def _create_hocr_word_span(
    characters: list[tuple[str, str]], word_bbox: tuple[int, int, int, int], namespace_map: dict
) -> etree.Element:
    word_span = [
        '<root xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n',
        (
            f"<span class='ocrx_word' title='"
            f"bbox {word_bbox[0]} {word_bbox[1]} {word_bbox[2]} {word_bbox[3]}"
            f"; x_wconf 64'>"
        ),
    ]
    for char, x_conf in characters:
        word_span.append(
            f"<span class='ocrx_cinfo' title='x_bboxes 0 0 0 0; x_conf {x_conf}'>{char}</span>"
        )
    word_span.append("</span>")
    word_span.append("</root>")
    root = etree.fromstring("\n".join(word_span))
    return root


def test_extract_word_from_hocr():
    characters = [
        ("w", "99.0"),
        ("o", "98.5"),
        ("r", "97.5"),
        ("d", "96.0"),
        ("!", "50.0"),
        ("@", "45.0"),
    ]
    word_bbox = (10, 9, 70, 22)
    agent = OCRAgentTesseract()
    word_span = _create_hocr_word_span(characters, word_bbox, agent.hocr_namespace)

    text = agent.extract_word_from_hocr(word_span, 0.0)
    assert text == "word!@"

    text = agent.extract_word_from_hocr(word_span, 0.960)
    assert text == "word"

    text = agent.extract_word_from_hocr(word_span, 0.990)
    assert text == "w"

    text = agent.extract_word_from_hocr(word_span, 0.999)
    assert text == ""


def test_hocr_to_dataframe():
    characters = [
        ("w", "99.0"),
        ("o", "98.5"),
        ("r", "97.5"),
        ("d", "96.0"),
        ("!", "50.0"),
        ("@", "45.0"),
    ]
    word_bbox = (10, 9, 70, 22)
    agent = OCRAgentTesseract()
    hocr = etree.tostring(_create_hocr_word_span(characters, word_bbox, agent.hocr_namespace))
    df = agent.hocr_to_dataframe(hocr=hocr, character_confidence_threshold=0.960)

    assert df.shape == (1, 5)
    assert df["left"].iloc[0] == 10
    assert df["top"].iloc[0] == 9
    assert df["width"].iloc[0] == 60
    assert df["height"].iloc[0] == 13
    assert df["text"].iloc[0] == "word"


def test_hocr_to_dataframe_when_no_prediction_empty_df():
    df = OCRAgentTesseract().hocr_to_dataframe(hocr="")

    assert df.shape == (0, 5)
    assert "left" in df.columns
    assert "top" in df.columns
    assert "width" in df.columns
    assert "height" in df.columns
    assert "text" in df.columns


@pytest.fixture
def mock_page(mock_ocr_layout, mock_layout):
    mock_page = MagicMock(PageLayout)
    mock_page.elements_array = mock_layout
    return mock_page


def test_supplement_layout_with_ocr(mock_ocr_get_instance, mocker, mock_page):
    from unstructured.partition.pdf_image.ocr import OCRAgent

    mocker.patch.object(OCRAgent, "get_layout_from_image", return_value=mock_ocr_layout)

    ocr.supplement_page_layout_with_ocr(
        mock_page,
        Image.new("RGB", (100, 100)),
        infer_table_structure=True,
        ocr_agent=OCR_AGENT_TESSERACT,
        ocr_languages="eng",
        table_ocr_agent=OCR_AGENT_PADDLE,
    )

    assert mock_ocr_get_instance.call_args_list[0][1] == {
        "language": "eng",
        "ocr_agent_module": OCR_AGENT_TESSERACT,
    }
    assert mock_ocr_get_instance.call_args_list[1][1] == {
        "language": "en",
        "ocr_agent_module": OCR_AGENT_PADDLE,
    }


def test_pass_down_agents(mock_ocr_get_instance, mocker, mock_page):
    from unstructured.partition.pdf_image.ocr import OCRAgent, PILImage

    mocker.patch.object(OCRAgent, "get_layout_from_image", return_value=mock_ocr_layout)
    mocker.patch.object(PILImage, "open", return_value=Image.new("RGB", (100, 100)))
    doc = MagicMock(DocumentLayout)
    doc.pages = [mock_page]

    ocr.process_file_with_ocr(
        "foo",
        doc,
        [],
        infer_table_structure=True,
        is_image=True,
        ocr_agent=OCR_AGENT_PADDLE,
        ocr_languages="eng",
        table_ocr_agent=OCR_AGENT_TESSERACT,
    )

    assert mock_ocr_get_instance.call_args_list[0][1] == {
        "language": "en",
        "ocr_agent_module": OCR_AGENT_PADDLE,
    }
    assert mock_ocr_get_instance.call_args_list[1][1] == {
        "language": "eng",
        "ocr_agent_module": OCR_AGENT_TESSERACT,
    }


# -- progress reporting (#2351) ---------------------------------------------------------------


def _echo_page_layout(**kwargs):
    return kwargs["page_layout"]


def test_process_file_with_ocr_reports_one_ocr_event_per_pdf_page(mocker):
    from unstructured.partition.pdf_image.ocr import PILImage
    from unstructured.partition.utils.progress import STAGE_OCR

    image_paths = ["page-1.png", "page-2.png", "page-3.png"]
    mocker.patch.object(ocr, "convert_pdf_to_image", return_value=image_paths)
    mocker.patch.object(PILImage, "open", return_value=Image.new("RGB", (10, 10)))
    mocker.patch.object(ocr, "supplement_page_layout_with_ocr", side_effect=_echo_page_layout)
    doc = MagicMock(DocumentLayout)
    doc.pages = [MagicMock(PageLayout) for _ in image_paths]
    events = []

    ocr.process_file_with_ocr("foo.pdf", doc, [], is_image=False, progress_callback=events.append)

    assert [(event.stage, event.pages_done, event.total_pages) for event in events] == [
        (STAGE_OCR, 1, 3),
        (STAGE_OCR, 2, 3),
        (STAGE_OCR, 3, 3),
    ]


def test_process_file_with_ocr_reports_one_ocr_event_per_image(mocker):
    from unstructured.partition.pdf_image.ocr import PILImage
    from unstructured.partition.utils.progress import STAGE_OCR

    mocker.patch.object(PILImage, "open", return_value=Image.new("RGB", (10, 10)))
    mocker.patch.object(ocr, "supplement_page_layout_with_ocr", side_effect=_echo_page_layout)
    doc = MagicMock(DocumentLayout)
    doc.pages = [MagicMock(PageLayout)]
    events = []

    ocr.process_file_with_ocr("foo.png", doc, [], is_image=True, progress_callback=events.append)

    assert [(event.stage, event.pages_done, event.total_pages) for event in events] == [
        (STAGE_OCR, 1, 1)
    ]


def test_process_file_with_ocr_emits_nothing_by_default(mocker):
    from unstructured.partition.pdf_image.ocr import PILImage

    mocker.patch.object(PILImage, "open", return_value=Image.new("RGB", (10, 10)))
    mocker.patch.object(ocr, "supplement_page_layout_with_ocr", side_effect=_echo_page_layout)
    doc = MagicMock(DocumentLayout)
    doc.pages = [MagicMock(PageLayout)]

    with patch("tqdm.auto.tqdm") as tqdm_cls:
        ocr.process_file_with_ocr("foo.png", doc, [], is_image=True)

    tqdm_cls.assert_not_called()


def test_process_data_with_ocr_forwards_progress_arguments(mocker):
    callback = MagicMock()
    process_file = mocker.patch.object(ocr, "process_file_with_ocr")

    ocr.process_data_with_ocr(
        b"not really a pdf",
        MagicMock(DocumentLayout),
        [],
        progress_callback=callback,
        show_progress=True,
    )

    assert process_file.call_args.kwargs["progress_callback"] is callback
    assert process_file.call_args.kwargs["show_progress"] is True


def test_process_file_with_ocr_uses_given_image_paths_without_rendering(mocker, tmp_path):
    from unstructured.partition.pdf_image.ocr import PILImage

    def fail_render(*args, **kwargs):
        raise AssertionError("pdf must not be rendered when image_paths are given")

    mocker.patch.object(ocr, "convert_pdf_to_image", side_effect=fail_render)
    seen = []

    def record(page_layout, image, **kwargs):
        seen.append((page_layout, image.size))
        return page_layout

    mocker.patch.object(ocr, "supplement_page_layout_with_ocr", side_effect=record)
    page_paths = []
    for i, size in enumerate(((50, 50), (60, 70))):
        page_path = tmp_path / f"page-{i}.png"
        PILImage.new("RGB", size).save(page_path)
        page_paths.append(str(page_path))
    doc = MagicMock(DocumentLayout)
    doc.pages = [MagicMock(), MagicMock()]

    events = []
    result = ocr.process_file_with_ocr(
        "foo.pdf",
        doc,
        [[], []],
        is_image=False,
        image_paths=page_paths,
        progress_callback=events.append,
    )

    assert seen == [(doc.pages[0], (50, 50)), (doc.pages[1], (60, 70))]
    assert [(e.stage, e.pages_done, e.total_pages) for e in events] == [
        ("ocr", 1, 2),
        ("ocr", 2, 2),
    ]
    assert result.pages == doc.pages


# -- positional `image_paths` compatibility ---------------------------------------------------

# -- `image_paths` is the 13th positional parameter of both OCR helpers (as before progress
# -- reporting was added); `progress_callback` and `show_progress` must come after it.
_POSITIONAL_ARGS_BEFORE_IMAGE_PATHS = (
    False,  # is_image
    False,  # infer_table_structure
    OCR_AGENT_TESSERACT,  # ocr_agent
    "eng",  # ocr_languages
    OCRMode.FULL_PAGE.value,  # ocr_mode
    72,  # pdf_image_dpi
    None,  # ocr_layout_dumper
    None,  # password
    OCR_AGENT_TESSERACT,  # table_ocr_agent
)


@pytest.mark.parametrize("func_name", ["process_data_with_ocr", "process_file_with_ocr"])
def test_ocr_helpers_keep_image_paths_as_thirteenth_positional_parameter(func_name):
    import inspect

    params = list(inspect.signature(getattr(ocr, func_name)).parameters)

    assert params[12] == "image_paths"
    assert params.index("progress_callback") > params.index("image_paths")
    assert params.index("show_progress") > params.index("image_paths")


def test_process_data_with_ocr_binds_positional_image_paths(mocker):
    process_file = mocker.patch.object(ocr, "process_file_with_ocr")
    page_paths = ["page-1.png", "page-2.png"]

    ocr.process_data_with_ocr(
        b"not really a pdf",
        MagicMock(DocumentLayout),
        [[], []],
        *_POSITIONAL_ARGS_BEFORE_IMAGE_PATHS,
        page_paths,
    )

    kwargs = process_file.call_args.kwargs
    assert kwargs["image_paths"] is page_paths
    assert kwargs["progress_callback"] is None
    assert kwargs["show_progress"] is False


def test_process_file_with_ocr_binds_positional_image_paths(mocker, tmp_path):
    from unstructured.partition.pdf_image.ocr import PILImage

    def fail_render(*args, **kwargs):
        raise AssertionError("pdf must not be rendered when image_paths are given")

    mocker.patch.object(ocr, "convert_pdf_to_image", side_effect=fail_render)
    report = mocker.patch.object(ocr, "report_page_progress", wraps=ocr.report_page_progress)
    seen = []

    def record(page_layout, image, **kwargs):
        seen.append((page_layout, image.size))
        return page_layout

    mocker.patch.object(ocr, "supplement_page_layout_with_ocr", side_effect=record)
    page_paths = []
    for i, size in enumerate(((50, 50), (60, 70))):
        page_path = tmp_path / f"page-{i}.png"
        PILImage.new("RGB", size).save(page_path)
        page_paths.append(str(page_path))
    doc = MagicMock(DocumentLayout)
    doc.pages = [MagicMock(), MagicMock()]

    result = ocr.process_file_with_ocr(
        "foo.pdf",
        doc,
        [[], []],
        *_POSITIONAL_ARGS_BEFORE_IMAGE_PATHS,
        page_paths,
    )

    assert seen == [(doc.pages[0], (50, 50)), (doc.pages[1], (60, 70))]
    assert result.pages == doc.pages
    # -- the page list must not have been bound to `progress_callback` --
    (stage, total_pages, progress_callback, show_progress), _ = report.call_args
    assert (stage, total_pages) == ("ocr", 2)
    assert progress_callback is None
    assert show_progress is False
