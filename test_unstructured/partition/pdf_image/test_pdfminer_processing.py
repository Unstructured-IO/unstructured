import io
import logging
import os
import tempfile
from unittest.mock import Mock, patch

import numpy as np
import pytest
from pdfminer.layout import LAParams, LTChar, LTContainer
from PIL import Image
from pypdf import PdfReader, PdfWriter
from unstructured_inference.constants import IsExtracted
from unstructured_inference.constants import Source as InferenceSource
from unstructured_inference.inference.elements import (
    EmbeddedTextRegion,
    Rectangle,
    TextRegion,
    TextRegions,
)
from unstructured_inference.inference.layout import DocumentLayout, LayoutElement, PageLayout
from unstructured_inference.inference.layoutelement import LayoutElements

from test_unstructured.unit_utils import example_doc_path
from unstructured.partition.auto import partition
from unstructured.partition.pdf_image.pdfminer_processing import (
    _aggregated_iou,
    _deduplicate_ltchars,
    _rotate_bboxes,
    _validate_bbox,
    aggregate_embedded_text_by_block,
    aggregate_embedded_text_by_blocks,
    bboxes1_is_almost_subregion_of_bboxes2,
    boxes_self_iou,
    calculate_bbox_area,
    calculate_intersection_area,
    clean_pdfminer_inner_elements,
    get_widget_text_from_annots,
    process_file_with_pdfminer,
    remove_duplicate_elements,
    text_is_embedded,
)
from unstructured.partition.pdf_image.pdfminer_utils import PagesToSkip
from unstructured.partition.utils.constants import Source

# A set of elements with pdfminer elements inside tables
deletable_elements_inside_table = [
    LayoutElement(
        bbox=Rectangle(0, 0, 100, 100),
        text="Table with inner elements",
        type="Table",
    ),
    LayoutElement(bbox=Rectangle(50, 50, 70, 70), text="text1", source=Source.PDFMINER),
    LayoutElement(bbox=Rectangle(70, 70, 80, 80), text="text2", source=Source.PDFMINER),
]

# A set of elements without pdfminer elements inside
# tables (no elements with source=Source.PDFMINER)
no_deletable_elements_inside_table = [
    LayoutElement(
        bbox=Rectangle(0, 0, 100, 100),
        text="Table with inner elements",
        type="Table",
        source=InferenceSource.YOLOX,
    ),
    LayoutElement(bbox=Rectangle(50, 50, 70, 70), text="text1", source=InferenceSource.YOLOX),
    LayoutElement(bbox=Rectangle(70, 70, 80, 80), text="text2", source=InferenceSource.YOLOX),
]
# A set of elements with pdfminer elements inside tables and other
# elements with source=Source.PDFMINER
# Note: there is some elements with source=Source.PDFMINER are not inside tables
mix_elements_inside_table = [
    LayoutElement(
        bbox=Rectangle(0, 0, 100, 100),
        text="Table1 with inner elements",
        type="Table",
        source=InferenceSource.YOLOX,
    ),
    LayoutElement(bbox=Rectangle(50, 50, 70, 70), text="Inside table1"),
    LayoutElement(bbox=Rectangle(70, 70, 80, 80), text="Inside table1", source=Source.PDFMINER),
    LayoutElement(
        bbox=Rectangle(150, 150, 170, 170),
        text="Outside tables",
        source=Source.PDFMINER,
    ),
    LayoutElement(
        bbox=Rectangle(180, 180, 200, 200),
        text="Outside tables",
        source=Source.PDFMINER,
    ),
    LayoutElement(
        bbox=Rectangle(0, 500, 100, 700),
        text="Table2 with inner elements",
        type="Table",
        source=InferenceSource.YOLOX,
    ),
    LayoutElement(bbox=Rectangle(0, 510, 50, 600), text="Inside table2", source=Source.PDFMINER),
    LayoutElement(bbox=Rectangle(0, 550, 70, 650), text="Inside table2", source=Source.PDFMINER),
]


def test_rotate_bboxes_matches_pil_rotation_directions():
    """_rotate_bboxes mirrors PIL.Image.rotate(angle, expand=True) (counter-clockwise)."""
    W, H = 100.0, 200.0  # portrait display-frame canvas
    coords = np.array([[10.0, 20.0, 30.0, 60.0]])

    # 0 / 360 are no-ops
    assert np.array_equal(_rotate_bboxes(coords, 0, W, H), coords)
    assert np.array_equal(_rotate_bboxes(coords, 360, W, H), coords)

    # 90 CCW (expand): x' = y, y' = W - x
    r90 = _rotate_bboxes(coords, 90, W, H)
    assert np.allclose(r90, [[20.0, W - 30.0, 60.0, W - 10.0]])
    # 180
    r180 = _rotate_bboxes(coords, 180, W, H)
    assert np.allclose(r180, [[W - 30.0, H - 60.0, W - 10.0, H - 20.0]])
    # 270 CCW
    assert np.allclose(_rotate_bboxes(coords, 270, W, H), [[H - 60.0, 10.0, H - 20.0, 30.0]])

    # rotating 90 then 270 (about the post-rotation H x W canvas) restores the original box
    assert np.allclose(_rotate_bboxes(r90, 270, H, W), coords)

    # outputs remain valid bboxes (x1 < x2, y1 < y2)
    for angle in (90, 180, 270):
        r = _rotate_bboxes(coords, angle, W, H)
        assert r[0, 0] < r[0, 2]
        assert r[0, 1] < r[0, 3]


@pytest.mark.parametrize(
    ("bbox", "is_valid"),
    [
        ([0, 1, 0, 1], False),
        ([0, 1, 1, 2], True),
        ([0, 1, 1, None], False),
        ([0, 1, 1, np.nan], False),
        ([0, 1, -1, 0], False),
        ([0, 1, -1, 2], False),
    ],
)
def test_valid_bbox(bbox, is_valid):
    assert _validate_bbox(bbox) is is_valid


@pytest.mark.parametrize(
    ("elements", "length_extra_info", "expected_document_length"),
    [
        (deletable_elements_inside_table, 1, 1),
        (no_deletable_elements_inside_table, 0, 3),
        (mix_elements_inside_table, 2, 5),
    ],
)
def test_clean_pdfminer_inner_elements(elements, length_extra_info, expected_document_length):
    # create a sample document with pdfminer elements inside tables
    page = PageLayout(number=1, image=Image.new("1", (1, 1)))
    page.elements_array = LayoutElements.from_list(elements)
    document_with_table = DocumentLayout(pages=[page])
    document = document_with_table

    # call the function to clean the pdfminer inner elements
    cleaned_doc = clean_pdfminer_inner_elements(document)

    # check that the pdfminer elements were stored in the extra_info dictionary
    assert len(cleaned_doc.pages[0].elements_array) == expected_document_length


elements_with_duplicate_images = [
    LayoutElement(
        bbox=Rectangle(0, 0, 100, 100),
        text="Image1",
        type="Image",
        source=Source.PDFMINER,
    ),
    LayoutElement(
        bbox=Rectangle(10, 10, 110, 110), text="Image1", type="Image", source=Source.PDFMINER
    ),
    LayoutElement(bbox=Rectangle(150, 150, 170, 170), text="Title1", type="Title"),
]

elements_without_duplicate_images = [
    LayoutElement(
        bbox=Rectangle(0, 0, 100, 100),
        text="Sample image",
        type="Image",
        source=Source.PDFMINER,
    ),
    LayoutElement(
        bbox=Rectangle(10, 10, 110, 110),
        text="Sample image with similar bbox",
        type="Image",
        source=Source.PDFMINER,
    ),
    LayoutElement(
        bbox=Rectangle(200, 200, 250, 250),
        text="Sample image",
        type="Image",
        source=Source.PDFMINER,
    ),
    LayoutElement(bbox=Rectangle(150, 150, 170, 170), text="Title1", type="Title"),
]


def test_aggregate_by_block():
    expected = "Inside region1 Inside region2"
    embedded_regions = TextRegions.from_list(
        [
            TextRegion.from_coords(0, 0, 300, 20, "Inside region1"),
            TextRegion.from_coords(0, 20, 300, 80, None),
            TextRegion.from_coords(0, 80, 200, 300, "Inside region2"),
            TextRegion.from_coords(250, 250, 350, 350, "Outside region"),
        ]
    )
    embedded_regions.is_extracted_array = np.array([IsExtracted.TRUE] * 4)
    target_region = TextRegions.from_list([TextRegion.from_coords(0, 0, 300, 300)])

    text, extracted = aggregate_embedded_text_by_block(target_region, embedded_regions)
    assert text == expected
    assert extracted.value == "true"


def test_aggregate_only_partially_fill_target():
    expected = "Inside region1"
    embedded_regions = TextRegions.from_list(
        [
            TextRegion.from_coords(0, 0, 20, 20, "Inside region1"),
        ]
    )
    embedded_regions.is_extracted_array = np.array([IsExtracted.TRUE])
    target_region = TextRegions.from_list([TextRegion.from_coords(0, 0, 300, 300)])

    text, extracted = aggregate_embedded_text_by_block(target_region, embedded_regions)
    assert text == expected
    assert extracted.value == "partial"


def test_aggregate_not_filling_target():
    embedded_regions = TextRegions.from_list(
        [
            TextRegion.from_coords(300, 0, 400, 20, "outside"),
        ]
    )
    embedded_regions.is_extracted_array = np.array([IsExtracted.TRUE])
    target_region = TextRegions.from_list([TextRegion.from_coords(0, 0, 300, 300)])

    text, extracted = aggregate_embedded_text_by_block(target_region, embedded_regions)
    assert text == ""
    assert extracted.value == "false"


@pytest.mark.parametrize("with_is_extracted", [True, False])
@pytest.mark.parametrize("max_cells", [1 << 18, 64])  # -- 64 forces many small chunks --
def test_aggregate_embedded_text_by_blocks_matches_per_block(
    with_is_extracted, max_cells, monkeypatch
):
    monkeypatch.setattr(
        "unstructured.partition.pdf_image.pdfminer_processing._MAX_SUBREGION_MASK_CELLS",
        max_cells,
    )
    rng = np.random.default_rng(0)
    for _ in range(50):
        n_src, n_tgt = int(rng.integers(0, 80)), int(rng.integers(0, 12))
        src_xy = rng.uniform(0, 1000, (n_src, 2))
        tgt_xy = rng.uniform(0, 800, (n_tgt, 2))
        sources = TextRegions(
            element_coords=np.hstack([src_xy, src_xy + rng.uniform(1, 60, (n_src, 2))]),
            texts=np.array([f"t{i}" if i % 7 else "" for i in range(n_src)], dtype=object),
            sources=np.array(["pdfminer"] * n_src, dtype=object),
            is_extracted_array=rng.choice(
                np.array([IsExtracted.TRUE, IsExtracted.PARTIAL], dtype=object), n_src
            ),
        )
        targets = TextRegions(
            element_coords=np.hstack([tgt_xy, tgt_xy + rng.uniform(1, 300, (n_tgt, 2))]),
            texts=np.array([None] * n_tgt, dtype=object),
            sources=np.array(["detector"] * n_tgt, dtype=object),
        )

        batched = aggregate_embedded_text_by_blocks(
            targets, sources, with_is_extracted=with_is_extracted
        )

        expected = [
            aggregate_embedded_text_by_block(targets.slice([j]), sources) for j in range(n_tgt)
        ]
        if not with_is_extracted:
            expected = [(text, None) for text, _ in expected]
        assert batched == expected


def _scalar_aggregated_iou(box1s, box2):
    """Reference: the per-box loop `_aggregated_iou` used before it was vectorized."""
    intersection = 0.0
    sum_areas = calculate_bbox_area(box2)
    for i in range(box1s.shape[0]):
        intersection += calculate_intersection_area(box1s[i, :], box2)
        sum_areas += calculate_bbox_area(box1s[i, :])
    union = sum_areas - intersection
    return 1.0 if union == 0 else intersection / union


@pytest.mark.parametrize(
    "dtype",
    [
        pytest.param(
            np.float32,
            # -- NumPy 1 promotes `0.0 + np.float32` to float64, so the old loop accumulated the
            # -- intersection in float64 there. Production coords are always float64. --
            marks=pytest.mark.skipif(
                np.lib.NumpyVersion(np.__version__) < "2.0.0",
                reason="float32 scalar promotion differs before NumPy 2 (NEP 50)",
            ),
        ),
        np.float64,
    ],
)
def test_aggregated_iou_matches_scalar_loop_bit_for_bit(dtype):
    # -- the result is compared against a coverage threshold, so a last-bit difference could
    # -- flip `is_extracted` at the boundary; require exact equality and the same dtype --
    rng = np.random.default_rng(0)
    for _ in range(500):
        n = int(rng.integers(1, 40))
        xy = rng.uniform(0, 2000, (n, 2))
        wh = rng.uniform(-5, 300, (n, 2))  # -- includes zero-size and inverted boxes --
        box1s = np.hstack([xy, xy + wh]).astype(dtype)
        box2 = np.array([100, 100, 900, 1500], dtype=dtype)

        expected = _scalar_aggregated_iou(box1s, box2)
        actual = _aggregated_iou(box1s, box2)

        assert actual == expected
        assert np.asarray(actual).dtype == np.asarray(expected).dtype


@pytest.mark.parametrize(
    ("coords1", "coords2", "expected"),
    [
        (
            [[0, 0, 10, 10], [10, 0, 20, 10], [10, 10, 20, 20]],
            [[0, 0, 10, 10], [0, 0, 12, 12]],
            [[True, True], [False, False], [False, False]],
        ),
        (
            [[0, 0, 10, 10], [10, 0, 20, 10], [10, 10, 20, 20]],
            [[0, 0, 10, 10], [10, 10, 22, 22], [0, 0, 5, 5]],
            [[True, False, False], [False, False, False], [False, True, False]],
        ),
        (
            [[0, 0, 10, 10], [10, 10, 10, 10]],
            [[0, 0, 10, 10], [10, 10, 22, 22], [0, 0, 5, 5]],
            [[True, False, False], [True, True, False]],
        ),
    ],
)
def test_bboxes1_is_almost_subregion_of_bboxes2(coords1, coords2, expected):
    bboxes1 = [Rectangle(*row) for row in coords1]
    bboxes2 = [Rectangle(*row) for row in coords2]
    np.testing.assert_array_equal(
        bboxes1_is_almost_subregion_of_bboxes2(bboxes1, bboxes2), expected
    )


@pytest.mark.parametrize(
    ("coords", "threshold", "expected"),
    [
        (
            [[0, 0, 10, 10], [2, 2, 12, 12], [10, 10, 20, 20]],
            0.5,
            [[True, True, False], [True, True, False], [False, False, True]],
        ),
        (
            [[0, 0, 10, 10], [2, 2, 12, 12], [10, 10, 20, 20]],
            0.9,
            [[True, False, False], [False, True, False], [False, False, True]],
        ),
        (
            [[0, 0, 10, 10], [10, 10, 10, 10]],
            0.5,
            [[True, False], [False, True]],
        ),
    ],
)
def test_boxes_self_iou(coords, threshold, expected):
    bboxes = [Rectangle(*row) for row in coords]
    np.testing.assert_array_equal(boxes_self_iou(bboxes, threshold), expected)


def test_remove_duplicate_elements():
    sample_elements = TextRegions.from_list(
        [
            EmbeddedTextRegion(bbox=Rectangle(0, 0, 10, 10), text="Text 1"),
            EmbeddedTextRegion(bbox=Rectangle(0, 0, 10, 10), text="Text 2"),
            EmbeddedTextRegion(bbox=Rectangle(20, 20, 30, 30), text="Text 3"),
        ]
    )

    result = remove_duplicate_elements(sample_elements)

    # Check that duplicates were removed and only 2 unique elements remain
    assert len(result) == 2
    assert result.texts.tolist() == ["Text 2", "Text 3"]
    assert result.element_coords.tolist() == [[0, 0, 10, 10], [20, 20, 30, 30]]


def test_remove_duplicate_elements_dense_page_is_not_decimated():
    """Pages with more than ~2000 elements are chunked internally; the dedup mask for each
    chunk must be offset by the chunk's global index. Otherwise rows in later chunks match
    themselves and are wrongly dropped, decimating dense pages."""
    # 2500 unique, non-overlapping boxes on a 50x50 grid (zero IoU between any two)
    unique = [
        EmbeddedTextRegion(
            bbox=Rectangle((i % 50) * 20, (i // 50) * 20, (i % 50) * 20 + 10, (i // 50) * 20 + 10),
            text=f"Text {i}",
        )
        for i in range(2500)
    ]
    # one exact duplicate of the first box, appended last so the pair spans two chunks
    duplicate = EmbeddedTextRegion(bbox=Rectangle(0, 0, 10, 10), text="Text 0 dup")
    sample_elements = TextRegions.from_list([*unique, duplicate])

    result = remove_duplicate_elements(sample_elements)

    # only the single cross-chunk duplicate pair collapses; every unique box is kept
    assert len(result) == 2500
    # the later element of the duplicate pair is the one retained
    assert "Text 0 dup" in result.texts.tolist()
    assert "Text 0" not in result.texts.tolist()


def test_process_file_with_pdfminer():
    layout, links = process_file_with_pdfminer(example_doc_path("pdf/layout-parser-paper-fast.pdf"))
    assert len(layout)
    assert "LayoutParser: A Uniﬁed Toolkit for Deep\n" in layout[0].texts
    assert links[0][0]["url"] == "https://layout-parser.github.io"


def test_process_file_with_pdfminer_is_extracted_array():
    layout, _ = process_file_with_pdfminer(example_doc_path("pdf/layout-parser-paper-fast.pdf"))
    # first page contains rotated text that are considered low fidelity, i.e., is_extracted=partial
    assert layout[0].is_extracted_array[0] is None
    assert all(is_extracted is IsExtracted.TRUE for is_extracted in layout[1].is_extracted_array)


def test_process_file_hidden_ocr_text():
    """Test processing a PDF that contains hidden OCR text layer."""
    layout, _ = process_file_with_pdfminer(example_doc_path("pdf/pdf-with-ocr-text.pdf"))
    assert all(is_extracted is None for is_extracted in layout[0].is_extracted_array[:-1])
    assert layout[0].is_extracted_array[-1] == IsExtracted.TRUE


def test_process_file_recovers_figure_overlay_text():
    """Text inside a Form XObject (LTFigure overlay) is recovered, not dropped.

    Regression test: such text is real, embedded text held as loose LTChars that pdfminer does not
    group into LTTextLine objects, so extract_text_objects (LTTextLine only) used to drop it. The
    fixture has "Printed Name:" in the main content stream and "Jane Doe" inside a form XObject.
    """
    layout, _ = process_file_with_pdfminer(example_doc_path("pdf/figure-overlay-text.pdf"))
    texts = " ".join(str(t) for page in layout for t in page.texts if t)
    assert "Printed Name:" in texts  # main content stream
    assert "Jane Doe" in texts  # figure-overlay text (dropped before the fix)


# A synthetic AcroForm: filled text fields whose values live only in widget annotations
# (the page content stream is empty), plus one empty field that must be skipped.
SYNTHETIC_FORM_FIELDS = [
    ("name", "Jane Doe", (40, 700, 300, 720)),
    ("date of birth", "1990-01-01", (40, 650, 300, 670)),
    ("address", "123 Main Street", (40, 600, 300, 620)),
    ("phone", "", (40, 550, 300, 570)),  # empty -> should be skipped
]


def _build_synthetic_form_pdf(path: str) -> None:
    """Write a 1-page PDF whose only text lives in AcroForm text-field (/Tx) widgets.

    The page content stream is empty, so pdfminer's normal text pass yields nothing; the
    values are reachable only through the widget annotations in ``page.annots``.
    """
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DictionaryObject,
        NameObject,
        NumberObject,
        TextStringObject,
    )

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page = writer.pages[0]

    refs = []
    for field_name, value, rect in SYNTHETIC_FORM_FIELDS:
        widget = DictionaryObject()
        widget[NameObject("/Type")] = NameObject("/Annot")
        widget[NameObject("/Subtype")] = NameObject("/Widget")
        widget[NameObject("/FT")] = NameObject("/Tx")
        widget[NameObject("/T")] = TextStringObject(field_name)
        widget[NameObject("/V")] = TextStringObject(value)
        widget[NameObject("/Rect")] = ArrayObject([NumberObject(c) for c in rect])
        refs.append(writer._add_object(widget))

    page[NameObject("/Annots")] = ArrayObject(refs)
    acro_form = DictionaryObject()
    acro_form[NameObject("/Fields")] = ArrayObject(refs)
    writer._root_object[NameObject("/AcroForm")] = writer._add_object(acro_form)

    with open(path, "wb") as f:
        writer.write(f)


def test_get_widget_text_from_annots_extracts_filled_text_fields():
    """The widget helper recovers filled /Tx field values and skips empty ones."""
    from pdfminer.pdfpage import PDFPage

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "form.pdf")
        _build_synthetic_form_pdf(pdf_path)
        with open(pdf_path, "rb") as fp:
            page = next(PDFPage.get_pages(fp))
            widgets = get_widget_text_from_annots(page.annots, height=792)

    texts = [w["text"] for w in widgets]
    assert texts == ["Jane Doe", "1990-01-01", "123 Main Street"]  # empty "phone" skipped
    # Every widget carries a valid bounding box.
    assert all(_validate_bbox(w["bbox"]) for w in widgets)


def test_get_widget_text_from_annots_decodes_utf16_text_without_bom():
    from pdfminer.psparser import PSLiteral

    widgets = get_widget_text_from_annots(
        [
            {
                "Subtype": PSLiteral("Widget"),
                "FT": PSLiteral("Tx"),
                "V": b"\xfe\xff\x00J\x00a\x00n\x00e",
                "Rect": (10, 80, 90, 95),
            }
        ],
        height=100,
    )

    assert widgets == [{"text": "Jane", "bbox": (10.0, 5.0, 90.0, 20.0)}]


def test_get_widget_text_from_annots_decodes_choice_field_value_arrays():
    from pdfminer.psparser import PSLiteral

    widgets = get_widget_text_from_annots(
        [
            {
                "Subtype": PSLiteral("Widget"),
                "FT": PSLiteral("Ch"),
                "V": [PSLiteral("ChoiceA"), b"\xfe\xff\x00C\x00h\x00o\x00i\x00c\x00e\x00B"],
                "Rect": (10, 70, 90, 95),
            }
        ],
        height=100,
    )

    assert widgets == [{"text": "ChoiceA\nChoiceB", "bbox": (10.0, 5.0, 90.0, 30.0)}]


def test_get_widget_text_from_annots_inherits_field_type_and_value_from_parent():
    """FT/V absent on the widget are inherited by walking up the /Parent chain.

    The intermediate parent is a direct dict (the case PDFObjRef-only traversal missed) and
    the root parent carries the inherited /FT, exercising multi-level inheritance.
    """
    from pdfminer.psparser import PSLiteral

    root_parent = {"FT": PSLiteral("Tx")}  # field type lives at the top of the hierarchy
    mid_parent = {"V": b"\xfe\xff\x00J\x00a\x00n\x00e", "Parent": root_parent}  # value mid-chain

    widgets = get_widget_text_from_annots(
        [
            {
                "Subtype": PSLiteral("Widget"),
                "Parent": mid_parent,  # neither FT nor V on the widget itself
                "Rect": (10, 80, 90, 95),
            }
        ],
        height=100,
    )

    assert widgets == [{"text": "Jane", "bbox": (10.0, 5.0, 90.0, 20.0)}]


def test_process_file_with_pdfminer_recovers_form_field_text():
    """The extracted (hi_res) layer includes AcroForm field values as text regions."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "form.pdf")
        _build_synthetic_form_pdf(pdf_path)
        layout, _ = process_file_with_pdfminer(pdf_path)

    texts = [str(t) for t in layout[0].texts if t]
    assert "Jane Doe" in texts
    assert "1990-01-01" in texts
    assert "123 Main Street" in texts
    # Widget-sourced regions are marked as extracted text.
    assert IsExtracted.TRUE in list(layout[0].is_extracted_array)


def test_process_file_with_pdfminer_reads_no_form_field_of_a_skipped_page(tmp_path):
    form_path, pdf_path = str(tmp_path / "form.pdf"), str(tmp_path / "two-forms.pdf")
    _build_synthetic_form_pdf(form_path)
    writer = PdfWriter()
    writer.append(form_path)
    writer.append(form_path)
    writer.write(pdf_path)
    page_object_numbers = tuple(p.indirect_reference.idnum for p in PdfReader(pdf_path).pages)

    layouts, links = process_file_with_pdfminer(
        pdf_path, skip_pages=PagesToSkip(frozenset({0}), page_object_numbers)
    )

    assert len(layouts) == len(links) == 2
    assert len(layouts[0]) == 0
    assert "Jane Doe" in layouts[1].texts


def test_partition_pdf_fast_recovers_form_field_text():
    """End-to-end: the fast strategy emits elements for filled form fields."""
    from unstructured.partition.pdf import partition_pdf

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "form.pdf")
        _build_synthetic_form_pdf(pdf_path)
        elements = partition_pdf(filename=pdf_path, strategy="fast")

    blob = "\n".join(el.text for el in elements)
    assert "Jane Doe" in blob
    assert "1990-01-01" in blob
    assert "123 Main Street" in blob


def _show_text(text: str, x: float, y: float) -> str:
    return f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET\n"


def _build_text_pdf(path: str, pages: list[dict], damaged: str | None = None) -> None:
    """Write a PDF that draws Helvetica text (font ``/F1``) from hand-written content streams.

    Each page is a dict with a ``content`` stream and optionally a ``mediabox`` (written as given,
    so its endpoints may be in any order), a ``rotate`` angle and ``forms``: Form XObjects keyed by
    resource name, each a dict with ``bbox``, ``content`` and optionally ``matrix`` and its own
    nested ``forms``. Every content stream can also draw ``/Im1``, a 1x1 grey image. ``links`` maps
    a URI to the rectangle of its link annotation. ``descent`` in the first page makes the font
    declare that descent.

    ``damaged`` leaves a key without a value in the dictionary of the ``"font"`` or of each
    ``"page"``, which pdfminer rejects until the page or the whole document has been repaired.
    """
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        FloatObject,
        NameObject,
        NumberObject,
        TextStringObject,
    )

    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )

    if "descent" in pages[0]:
        font.get_object().update(
            {
                NameObject("/BaseFont"): NameObject("/Custom"),
                NameObject("/FirstChar"): NumberObject(32),
                NameObject("/Widths"): ArrayObject([NumberObject(500)] * 95),
                NameObject("/FontDescriptor"): DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/FontDescriptor"),
                        NameObject("/FontName"): NameObject("/Custom"),
                        NameObject("/Descent"): NumberObject(pages[0]["descent"]),
                    }
                ),
            }
        )
    if damaged == "font":
        font.get_object()[NameObject("/Damaged")] = NameObject("/Value")

    image = DecodedStreamObject()
    image.set_data(b"\x80")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    image = writer._add_object(image)

    def rect(values) -> ArrayObject:
        return ArrayObject([FloatObject(v) for v in values])

    def resources(forms: dict) -> DictionaryObject:
        xobjects = {NameObject(f"/{name}"): form(spec) for name, spec in forms.items()}
        xobjects[NameObject("/Im1")] = image
        return DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
                NameObject("/XObject"): DictionaryObject(xobjects),
            }
        )

    def form(spec: dict):
        stream = DecodedStreamObject()
        stream.set_data(spec["content"].encode())
        stream[NameObject("/Type")] = NameObject("/XObject")
        stream[NameObject("/Subtype")] = NameObject("/Form")
        stream[NameObject("/BBox")] = rect(spec["bbox"])
        if "matrix" in spec:
            stream[NameObject("/Matrix")] = rect(spec["matrix"])
        stream[NameObject("/Resources")] = resources(spec.get("forms", {}))
        return writer._add_object(stream)

    for spec in pages:
        writer.add_blank_page(width=612, height=792)
        page = writer.pages[-1]
        page[NameObject("/MediaBox")] = rect(spec.get("mediabox", (0, 0, 612, 792)))
        if "rotate" in spec:
            page[NameObject("/Rotate")] = NumberObject(spec["rotate"])
        page[NameObject("/Resources")] = resources(spec.get("forms", {}))
        content = DecodedStreamObject()
        content.set_data(spec["content"].encode())
        page[NameObject("/Contents")] = writer._add_object(content)
        links = [
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Link"),
                    NameObject("/Rect"): rect(link_rect),
                    NameObject("/A"): DictionaryObject(
                        {
                            NameObject("/S"): NameObject("/URI"),
                            NameObject("/URI"): TextStringObject(uri),
                        }
                    ),
                }
            )
            for uri, link_rect in spec.get("links", {}).items()
        ]
        if links:
            page[NameObject("/Annots")] = ArrayObject(links)
        if damaged == "page":
            page[NameObject("/Damaged")] = NameObject("/Value")

    data = io.BytesIO()
    writer.write(data)
    with open(path, "wb") as f:
        # -- same length, so the offsets in the cross-reference table stay right --
        f.write(data.getvalue().replace(b"/Damaged /Value", b"/Damaged       "))


def _hi_res_text_layer(
    pages: list[dict], damaged: str | None = None
) -> list[list[tuple[str, tuple[float, ...]]]]:
    """Text regions and their coordinates that the hi_res text layer extracts, per page."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        _build_text_pdf(pdf_path, pages, damaged)
        layout, _ = process_file_with_pdfminer(pdf_path)
    return [
        [
            (str(text).strip(), tuple(round(float(c), 2) for c in coords))
            for text, coords in zip(page.texts, page.element_coords)
            if text
        ]
        for page in layout
    ]


def _fast_elements(pages: list[dict], damaged: str | None = None) -> list[tuple[int, str, tuple]]:
    """Page number, text and coordinates of each element the fast strategy returns."""
    from unstructured.partition.pdf import partition_pdf

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        _build_text_pdf(pdf_path, pages, damaged)
        elements = partition_pdf(filename=pdf_path, strategy="fast")
    return [
        (el.metadata.page_number, el.text, tuple(el.metadata.coordinates.points)) for el in elements
    ]


# Text a page content stream places relative to a 612x792 MediaBox: two lines inside the page,
# one straddling the bottom edge, and four entirely outside it.
ON_PAGE_TEXT = [("Visible heading", 72, 700), ("Visible body line", 72, 600)]
STRADDLING_TEXT = [("Straddling bottom edge", 72, -4)]
OFF_PAGE_TEXT = [
    ("Hidden below page", 72, -200),
    ("Hidden above page", 72, 1000),
    ("Hidden left of page", -400, 500),
    ("Hidden right of page", 700, 500),
]
OFF_PAGE_TEXT_PAGE = {
    "content": "".join(
        _show_text(text, x, y) for text, x, y in ON_PAGE_TEXT + STRADDLING_TEXT + OFF_PAGE_TEXT
    )
}


def test_process_file_with_pdfminer_drops_text_outside_the_page():
    [texts] = _hi_res_text_layer([OFF_PAGE_TEXT_PAGE])

    texts = [text for text, _ in texts]
    for text, _, _ in ON_PAGE_TEXT + STRADDLING_TEXT:
        assert text in texts
    for text, _, _ in OFF_PAGE_TEXT:
        assert text not in texts


def test_partition_pdf_fast_drops_text_outside_the_page():
    blob = "\n".join(text for _, text, _ in _fast_elements([OFF_PAGE_TEXT_PAGE]))

    for text, _, _ in ON_PAGE_TEXT + STRADDLING_TEXT:
        assert text in blob
    for text, _, _ in OFF_PAGE_TEXT:
        assert text not in blob


def test_pdf_with_only_offpage_text_has_no_extractable_text():
    """So the "auto" strategy does not pick "fast" for it."""
    from unstructured.partition.pdf import _pdfminer_pages_have_text

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        content = "".join(_show_text(text, x, y) for text, x, y in OFF_PAGE_TEXT)
        _build_text_pdf(pdf_path, [{"content": content}])
        with open(pdf_path, "rb") as f:
            assert not _pdfminer_pages_have_text(f, pdf_path, metadata_last_modified=None)


# A page whose visible text is mostly drawn through Form XObjects. Read as origin, width and
# height rather than as corners, the /BBox of each of the first three forms would put the form
# entirely off the page. "OffPageContent" has a box covering the page but draws only above it.
FORM_PAGE = {
    "content": (
        _show_text("Ordinary page heading", 72, 700)
        + "q /NegativeOrigin Do Q\n"
        + "q /Scaled Do Q\n"
        + "q /Outer Do Q\n"
        + "q 1 0 0 1 72 -20 cm /Straddling Do Q\n"
        + "q 1 0 0 1 72 -1000 cm /BelowPage Do Q\n"
        + "q /OffPageContent Do Q\n"
    ),
    "forms": {
        "NegativeOrigin": {
            "bbox": (-100, 0, 100, 100),
            "content": _show_text("Negative origin form", 20, 20),
        },
        "Scaled": {
            "bbox": (-100, -100, 100, 100),
            "matrix": (2, 0, 0, 2, 0, 300),
            "content": _show_text("Scaled form", 20, 20),
        },
        "Outer": {
            "bbox": (-200, 0, 100, 400),
            "content": "q 1 0 0 1 0 100 cm /Inner Do Q\n",
            "forms": {
                "Inner": {
                    "bbox": (-100, 0, 100, 100),
                    "content": _show_text("Nested form", 20, 20),
                },
            },
        },
        "Straddling": {
            "bbox": (0, 0, 300, 50),
            "content": _show_text("Straddling form", 0, 15),
        },
        "BelowPage": {
            "bbox": (0, 0, 300, 50),
            "content": _show_text("Form placed below the page", 0, 15),
        },
        "OffPageContent": {
            "bbox": (-2000, -2000, 2000, 2000),
            "content": _show_text("Form text above the page", 72, 1200),
        },
    },
}
# -- where each visible form starts drawing its text, in PDF page coordinates --
VISIBLE_FORM_TEXT_ORIGINS = {
    "Negative origin form": (20, 20),
    "Scaled form": (40, 340),
    "Nested form": (20, 120),
    "Straddling form": (72, -5),
}
VISIBLE_FORM_TEXT = ["Ordinary page heading", *VISIBLE_FORM_TEXT_ORIGINS]
EXTERNAL_FORM_TEXT = ["Form placed below the page", "Form text above the page"]


def test_partition_pdf_fast_keeps_visible_form_xobject_text():
    blob = "\n".join(text for _, text, _ in _fast_elements([FORM_PAGE]))

    for text in VISIBLE_FORM_TEXT:
        assert blob.count(text) == 1
    for text in EXTERNAL_FORM_TEXT:
        assert text not in blob


def test_partition_pdf_fast_places_form_xobject_text_inside_its_element_box():
    elements = {text: points for _, text, points in _fast_elements([FORM_PAGE])}

    for text, (x, y) in VISIBLE_FORM_TEXT_ORIGINS.items():
        [points] = [points for element_text, points in elements.items() if text in element_text]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        # -- element coordinates are measured from the top of the 792pt page --
        assert min(xs) <= x < max(xs)
        assert min(ys) <= 792 - y - 1 < max(ys)


def test_process_file_with_pdfminer_keeps_visible_form_xobject_text():
    [regions] = _hi_res_text_layer([FORM_PAGE])

    blob = "\n".join(text for text, _ in regions)
    for text in VISIBLE_FORM_TEXT:
        assert blob.count(text) == 1
    for text in EXTERNAL_FORM_TEXT:
        assert text not in blob


# A form that draws visible and off-page text in turn, directly and through a nested form. The
# straddling line keeps all of its text, including the characters beyond the right edge.
MIXED_FORM_PAGE = {
    "content": _show_text("Ordinary page heading", 72, 740) + "q /Mixed Do Q\n",
    "forms": {
        "Mixed": {
            "bbox": (0, -2000, 2000, 2000),
            "content": (
                _show_text("First visible", 72, 700)
                + _show_text("Hidden below", 72, -300)
                + _show_text("Second visible", 72, 600)
                + _show_text("Hidden right", 900, 500)
                + _show_text("Straddling the right edge", 560, 500)
                + "q /Inner Do Q\n"
                + _show_text("Last visible", 72, 300)
            ),
            "forms": {
                "Inner": {
                    "bbox": (0, -2000, 2000, 2000),
                    "content": (
                        _show_text("Hidden above", 72, 1200)
                        + _show_text("Nested visible", 72, 400)
                        + _show_text("Hidden left", -400, 400)
                    ),
                },
            },
        },
    },
}
MIXED_FORM_VISIBLE_TEXT = [
    "First visible",
    "Second visible",
    "Straddling the right edge",
    "Nested visible",
    "Last visible",
]


def test_partition_pdf_fast_drops_offpage_text_from_a_form_with_visible_text():
    texts = [text for _, text, _ in _fast_elements([MIXED_FORM_PAGE])]

    # -- the form keeps its drawing order, and the words around a dropped line stay apart --
    assert sorted(texts) == [" ".join(MIXED_FORM_VISIBLE_TEXT), "Ordinary page heading"]


def test_process_file_with_pdfminer_drops_offpage_text_from_a_form_with_visible_text():
    [regions] = _hi_res_text_layer([MIXED_FORM_PAGE])

    assert sorted(text for text, _ in regions) == sorted(
        ["Ordinary page heading", *MIXED_FORM_VISIBLE_TEXT]
    )


def test_fast_rotated_form_line_separates_horizontal_runs_at_page_edge():
    content = (
        _show_text("Total", 574, 700)
        + "BT /F1 12 Tf 0 1 -1 0 80 250 Tm (SIDE) Tj ET\n"
        + _show_text("SECRET", 614, 700)
    )
    page = {
        "content": "q /Fm Do Q\n",
        "forms": {"Fm": {"bbox": (0, 0, 700, 792), "content": content}},
    }
    assert [text for _, text, _ in _fast_elements([page])] == ["TotalSIDE"]


@pytest.mark.parametrize("graphic", ["0 0 10 10 re S", "q 10 0 0 10 0 0 cm /Im1 Do Q", "/Inner Do"])
def test_fast_graphics_before_rotated_form_text_keep_both_pages(graphic):
    """A run without characters must not abort extraction or expose off-page text."""
    form = {
        "bbox": (0, 0, 700, 792),
        "content": (
            f"{graphic}\n"
            "BT /F1 12 Tf 0 1 -1 0 80 250 Tm (SIDE) Tj ET\n" + _show_text("SECRET", 614, 700)
        ),
        "forms": {"Inner": {"bbox": (0, 0, 10, 10), "content": "0 0 10 10 re S"}},
    }
    pages = [
        {"content": "q /Fm Do Q", "forms": {"Fm": form}},
        {"content": _show_text("Second page", 72, 700)},
    ]
    assert [(page, text) for page, text, _ in _fast_elements(pages)] == [
        (1, "SIDE"),
        (2, "Second page"),
    ]


@pytest.mark.parametrize("matrix", ["0 1 -1 0", "0 -1 1 0"])
def test_fast_consecutive_rotated_form_lines_have_a_space(matrix):
    content = f"BT /F1 12 Tf {matrix} 250 400 Tm 14 TL (Ship to:) Tj T* (Jane Roe) Tj ET"
    page = {
        "content": "q /Fm Do Q\n",
        "forms": {"Fm": {"bbox": (0, 0, 612, 792), "content": content}},
    }
    assert [text for _, text, _ in _fast_elements([page])] == ["Ship to: Jane Roe"]


def test_form_text_is_grouped_into_lines_with_the_callers_pdfminer_settings():
    from unstructured.partition.pdf import partition_pdf

    content = _show_text("Visible", 500, 700) + _show_text("far right", 700, 700)
    page = {
        "content": "q /Fm Do Q\n",
        "forms": {"Fm": {"bbox": (0, 0, 2000, 792), "content": content}},
    }
    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        _build_text_pdf(pdf_path, [page])
        [default] = partition_pdf(pdf_path, strategy="fast")
        [wide_margin] = partition_pdf(pdf_path, strategy="fast", pdfminer_char_margin=50)

    assert default.text == "Visible"
    # -- with this margin both runs are one line, and that line straddles the page edge --
    assert "far right" in wide_margin.text


# Lines spaced closely enough for pdfminer to group them into one text box. The first is above the
# page and the second straddles its top edge. Each link covers the first word of a line.
MIXED_TEXT_BOX_PAGE = {
    "content": (
        _show_text("Hidden line above the page", 72, 800)
        + _show_text("Straddling line", 72, 786)
        + _show_text("Linked words in a visible line", 72, 772)
    ),
    "links": {
        "https://example.com/hidden": (72, 798, 110, 811),
        "https://example.com/visible": (72, 770, 108, 783),
    },
}


def test_partition_pdf_fast_drops_offpage_lines_from_a_text_box_with_visible_lines():
    from unstructured.partition.pdf import partition_pdf

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        _build_text_pdf(pdf_path, [MIXED_TEXT_BOX_PAGE])
        [element] = partition_pdf(filename=pdf_path, strategy="fast")

    assert element.text == "Straddling line Linked words in a visible line"
    # -- the element box spans the remaining lines: the straddling one ends 3.5pt above the page --
    ys = [y for _, y in element.metadata.coordinates.points]
    assert -6 < min(ys) < 0 < max(ys) < 24
    # -- the link still points at its own word, and the link on the dropped line is gone --
    [link] = element.metadata.links
    assert link["url"] == "https://example.com/visible"
    assert link["text"] == "Linked"
    assert element.text[link["start_index"] :].startswith("Linked words")


def test_process_file_with_pdfminer_drops_offpage_lines_from_a_text_box_with_visible_lines():
    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "test.pdf")
        _build_text_pdf(pdf_path, [MIXED_TEXT_BOX_PAGE])
        [layout], [links] = process_file_with_pdfminer(pdf_path)

    assert list(layout.texts) == ["Straddling line\n", "Linked words in a visible line\n"]
    # -- link offsets count the returned text only --
    [link] = links
    assert link["url"] == "https://example.com/visible"
    assert "".join(layout.texts)[link["start_index"] :].startswith("Linked words")


@pytest.mark.parametrize("rotate", [90, 180, 270])
def test_offpage_text_is_dropped_from_mixed_forms_and_text_boxes_on_rotated_pages(rotate):
    pages = [{**MIXED_FORM_PAGE, "rotate": rotate}, {**MIXED_TEXT_BOX_PAGE, "rotate": rotate}]
    form_text = ["Ordinary page heading", *MIXED_FORM_VISIBLE_TEXT]
    hi_res_form_text = form_text.copy()
    if rotate != 180:
        # -- pdfminer makes each character of sideways text a line of its own, so only the
        # -- characters of the straddling text that reach the page are kept
        hi_res_form_text[form_text.index("Straddling the right edge")] = "Straddling"
    text_box_text = ["Straddling line", "Linked words in a visible line"]

    fast = _fast_elements(pages)
    # -- the form keeps its drawing order --
    assert " ".join(form_text[1:]) in [text for _, text, _ in fast]
    for page_number, regions in enumerate(_hi_res_text_layer(pages), start=1):
        fast_text = [form_text, text_box_text][page_number - 1]
        hi_res_text = [hi_res_form_text, text_box_text][page_number - 1]
        assert _letters(text for number, text, _ in fast if number == page_number) == _letters(
            fast_text
        )
        assert _letters(text for text, _ in regions) == _letters(hi_res_text)


@pytest.mark.parametrize(
    ("damaged", "expected_log"),
    [("font", "Repairing the PDF page 1 ..."), ("page", "Repairing the PDF document ...")],
)
@pytest.mark.parametrize("mediabox", [(0, 0, 612, 792), (612, 792, 0, 0)])
def test_offpage_text_is_dropped_from_repaired_pdfs(damaged, expected_log, mediabox, caplog):
    pages = [
        {**page, "mediabox": mediabox}
        for page in (OFF_PAGE_TEXT_PAGE, FORM_PAGE, MIXED_FORM_PAGE, MIXED_TEXT_BOX_PAGE)
    ]
    caplog.set_level(logging.INFO)

    fast = _fast_elements(pages, damaged)
    hi_res = _hi_res_text_layer(pages, damaged)

    assert expected_log in caplog.text
    # -- the same output as from an undamaged PDF, without the text that is off the page --
    assert fast == _fast_elements(pages)
    assert hi_res == _hi_res_text_layer(pages)
    visible_text = [text for text, _, _ in ON_PAGE_TEXT + STRADDLING_TEXT]
    visible_text += VISIBLE_FORM_TEXT + MIXED_FORM_VISIBLE_TEXT + ["Straddling line", "Linked"]
    for blob in (
        "\n".join(text for _, text, _ in fast),
        "\n".join(text for regions in hi_res for text, _ in regions),
    ):
        assert all(text in blob for text in visible_text)
        assert not any(text in blob for text in ["Hidden", *EXTERNAL_FORM_TEXT])


def test_visible_text_is_kept_when_a_wrong_font_descent_moves_its_box_off_the_page():
    page = {
        "descent": -1200,
        "content": (
            _show_text("Visible heading", 72, 700)
            + _show_text("Visible footer", 72, 2)
            + _show_text("Hidden below", 72, -20)
            + "q /Fm Do Q\n"
        ),
        "forms": {
            "Fm": {
                "bbox": (0, -100, 612, 792),
                "content": _show_text("Form footer", 300, 2) + _show_text("Hidden form", 300, -20),
            }
        },
    }
    expected = ["Form footer", "Visible footer", "Visible heading"]

    [regions] = _hi_res_text_layer([page])
    assert sorted(text for text, _ in regions) == expected
    assert sorted(text for _, text, _ in _fast_elements([page])) == expected


def test_process_file_with_pdfminer_drops_images_outside_the_page():
    page = {
        "content": (
            "q 100 0 0 100 100 500 cm /Im1 Do Q\n"  # inside the page
            "q 100 0 0 100 -50 300 cm /Im1 Do Q\n"  # straddles the left edge
            "q 100 0 0 100 -400 300 cm /Im1 Do Q\n"  # left of the page
            "q 100 0 0 100 100 -500 cm /Im1 Do Q\n"  # below the page
            "q 100 0 0 100 100 792 cm /Im1 Do Q\n"  # touches the top edge from outside
        )
    }
    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, "images.pdf")
        _build_text_pdf(pdf_path, [page])
        [layout], _ = process_file_with_pdfminer(pdf_path, dpi=72)

    image_coords = [
        tuple(float(c) for c in coords)
        for coords, class_id in zip(layout.element_coords, layout.element_class_ids)
        if class_id == 1
    ]
    assert image_coords == [(100.0, 192.0, 200.0, 292.0), (-50.0, 392.0, 50.0, 492.0)]


MEDIABOX_VISIBLE_TEXT = ["Visible heading", "Visible footer"]


def _mediabox_page(mediabox: tuple[float, float, float, float], rotate: int = 0) -> dict:
    """A page that draws text inside and outside `mediabox`, relative to its lower-left corner."""
    x0, y0 = min(mediabox[0], mediabox[2]), min(mediabox[1], mediabox[3])
    return {
        "mediabox": mediabox,
        "rotate": rotate,
        "content": (
            _show_text("Visible heading", x0 + 72, y0 + 700)
            + _show_text("Visible footer", x0 + 300, y0 + 40)
            + _show_text("Hidden below page", x0 + 72, y0 - 300)
            + _show_text("Hidden right of page", x0 + 700, y0 + 400)
        ),
    }


def _letters(texts) -> list[str]:
    return sorted(char for text in texts for char in text if not char.isspace())


@pytest.mark.parametrize(
    ("mediabox", "ordered"),
    [
        ((612, 792, 0, 0), (0, 0, 612, 792)),
        ((612, 0, 0, 792), (0, 0, 612, 792)),
        ((0, 792, 612, 0), (0, 0, 612, 792)),
        ((100, 200, 712, 992), (100, 200, 712, 992)),
        ((712, 992, 100, 200), (100, 200, 712, 992)),
        ((-300, 400, 312, -392), (-300, -392, 312, 400)),
        # -- PDF viewers show a page whose box has no area as US Letter --
        ((0, 0, 0, 0), (0, 0, 612, 792)),
        ((0, 0, 612, 0), (0, 0, 612, 792)),
    ],
)
@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_reversed_or_empty_mediabox_does_not_change_extracted_text(mediabox, ordered, rotate):
    # -- a second, ordinary page keeps the document extractable even if the first loses its text --
    pages = [_mediabox_page(mediabox, rotate), _mediabox_page((0, 0, 612, 792))]
    ordered_pages = [_mediabox_page(ordered, rotate), _mediabox_page((0, 0, 612, 792))]

    fast = _fast_elements(pages)
    hi_res = _hi_res_text_layer(pages)
    assert fast == _fast_elements(ordered_pages)
    assert hi_res == _hi_res_text_layer(ordered_pages)

    # -- exactly the visible text survives; rotated text may come out one glyph per element --
    for page_number, regions in enumerate(hi_res, start=1):
        assert _letters(text for number, text, _ in fast if number == page_number) == _letters(
            MEDIABOX_VISIBLE_TEXT
        )
        assert _letters(text for text, _ in regions) == _letters(MEDIABOX_VISIBLE_TEXT)
    if rotate == 0:
        assert sorted(text for text, _ in hi_res[0]) == sorted(MEDIABOX_VISIBLE_TEXT)


@patch("unstructured.partition.pdf_image.pdfminer_utils.LAParams", return_value=LAParams())
def test_laprams_are_passed_from_partition_to_pdfminer(pdfminer_mock):
    partition(
        filename=example_doc_path("pdf/layout-parser-paper-fast.pdf"),
        pdfminer_line_margin=1.123,
        pdfminer_char_margin=None,
        pdfminer_line_overlap=0.0123,
        pdfminer_word_margin=3.21,
    )
    assert pdfminer_mock.call_args.kwargs == {
        "line_margin": 1.123,
        "line_overlap": 0.0123,
        "word_margin": 3.21,
    }


def create_mock_ltchar(text, invisible=False, rotated=False):
    """Create a mock LTChar object"""

    graphicstate = Mock()
    matrix = (1, 0.5, 0, 1, 0, 0) if rotated else (1, 0, 0, 1, 0, 0)

    char = LTChar(
        matrix=matrix,  # transformation matrix
        font=Mock(),  # you'd need to mock PDFFont
        fontsize=12,
        scaling=1,
        rise=0,
        text=text,
        textwidth=10,
        textdisp=(0, 1),
        ncs=Mock(),
        graphicstate=graphicstate,
    )
    if invisible:
        char.rendermode = 3
    else:
        char.rendermode = 0

    return char


def create_mock_ltcontainer(chars):
    """Create a mock LTContainer with LTChar objects"""
    container = LTContainer(bbox=(0, 0, 1, 1))

    # The container should be iterable
    container.extend(chars)

    return container


# Now you can use it in tests
def test_text_is_embedded():
    chars = [
        create_mock_ltchar("H"),
        create_mock_ltchar("e"),
        create_mock_ltchar("l"),
        create_mock_ltchar("l", rotated=True),
        create_mock_ltchar("o", invisible=True),
    ]

    container = create_mock_ltcontainer(chars)

    assert text_is_embedded(container, threshold=0.5)
    assert not text_is_embedded(container, threshold=0.3)


# -- Tests for _deduplicate_ltchars (fake bold fix) --


def _create_positioned_ltchar(text: str, x0: float, y0: float) -> LTChar:
    """Create an LTChar with a specific position for deduplication testing."""
    graphicstate = Mock()
    # Matrix format: (a, b, c, d, e, f) where e=x, f=y for translation
    matrix = (1, 0, 0, 1, x0, y0)

    char = LTChar(
        matrix=matrix,
        font=Mock(),
        fontsize=12,
        scaling=1,
        rise=0,
        text=text,
        textwidth=10,
        textdisp=(0, 1),
        ncs=Mock(),
        graphicstate=graphicstate,
    )
    return char


class TestDeduplicateLtchars:
    """Tests for _deduplicate_ltchars function."""

    def test_empty_list_returns_empty(self):
        """Empty character list should return empty list."""
        result = _deduplicate_ltchars([], threshold=3.0)
        assert result == []

    def test_threshold_zero_disables_deduplication(self):
        """Threshold of 0 should disable deduplication and return original list."""
        chars = [
            _create_positioned_ltchar("A", 10.0, 20.0),
            _create_positioned_ltchar("A", 10.5, 20.0),  # Would be duplicate
        ]
        result = _deduplicate_ltchars(chars, threshold=0)
        assert len(result) == 2

    def test_fake_bold_duplicates_removed(self):
        """Fake bold (double-rendered) characters should be deduplicated."""
        # Simulate "AB" rendered as "AABB" with fake bold
        chars = [
            _create_positioned_ltchar("A", 10.0, 20.0),
            _create_positioned_ltchar("A", 10.5, 20.0),  # Duplicate - close position
            _create_positioned_ltchar("B", 25.0, 20.0),
            _create_positioned_ltchar("B", 25.5, 20.0),  # Duplicate - close position
        ]
        result = _deduplicate_ltchars(chars, threshold=3.0)
        assert len(result) == 2
        assert result[0].get_text() == "A"
        assert result[1].get_text() == "B"

    def test_legitimate_repeated_chars_preserved(self):
        """Legitimate repeated characters at different positions should be preserved."""
        # "AA" where both A's are at legitimately different positions
        chars = [
            _create_positioned_ltchar("A", 10.0, 20.0),
            _create_positioned_ltchar("A", 25.0, 20.0),  # Far enough - not duplicate
        ]
        result = _deduplicate_ltchars(chars, threshold=3.0)
        assert len(result) == 2

    def test_single_char_returns_single(self):
        """Single character should return single character."""
        chars = [_create_positioned_ltchar("X", 10.0, 20.0)]
        result = _deduplicate_ltchars(chars, threshold=3.0)
        assert len(result) == 1
        assert result[0].get_text() == "X"

    def test_mixed_duplicates_and_normal(self):
        """Mix of duplicated and normal characters should be handled correctly."""
        # "HELLO" where only H and L are fake-bold
        chars = [
            _create_positioned_ltchar("H", 10.0, 20.0),
            _create_positioned_ltchar("H", 10.5, 20.0),  # Duplicate
            _create_positioned_ltchar("E", 20.0, 20.0),  # Normal
            _create_positioned_ltchar("L", 30.0, 20.0),
            _create_positioned_ltchar("L", 30.5, 20.0),  # Duplicate
            _create_positioned_ltchar("L", 40.0, 20.0),  # Second L (normal, different position)
            _create_positioned_ltchar("O", 50.0, 20.0),  # Normal
        ]
        result = _deduplicate_ltchars(chars, threshold=3.0)
        assert len(result) == 5
        text = "".join(c.get_text() for c in result)
        assert text == "HELLO"
