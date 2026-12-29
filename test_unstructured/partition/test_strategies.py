import sys
from types import ModuleType

import pytest

from test_unstructured.unit_utils import example_doc_path
from unstructured.documents.elements import Text
from unstructured.partition import pdf, strategies
from unstructured.partition.utils.constants import (
    OCR_AGENT_GOOGLEVISION,
    OCR_AGENT_PADDLE,
    PartitionStrategy,
)


@pytest.mark.parametrize(
    "strategy",
    [
        PartitionStrategy.AUTO,
        PartitionStrategy.FAST,
        PartitionStrategy.OCR_ONLY,
        PartitionStrategy.HI_RES,
    ],
)
def test_validate_strategy(strategy):
    # Nothing should raise for a valid strategy
    strategies.validate_strategy(strategy=strategy)


def test_validate_strategy_raises_for_fast_strategy():
    with pytest.raises(ValueError):
        strategies.validate_strategy(strategy=PartitionStrategy.FAST, is_image=True)


def test_validate_strategy_raises_for_bad_strategy():
    with pytest.raises(ValueError):
        strategies.validate_strategy("totally_guess_the_text")


@pytest.mark.parametrize(
    ("filename", "from_file", "expected"),
    [
        ("layout-parser-paper-fast.pdf", True, True),
        ("copy-protected.pdf", True, True),
        ("loremipsum-flat.pdf", True, False),
        ("layout-parser-paper-fast.pdf", False, True),
        ("copy-protected.pdf", False, True),
        ("loremipsum-flat.pdf", False, False),
    ],
)
def test_is_pdf_text_extractable(filename, from_file, expected):
    filename = example_doc_path(f"pdf/{filename}")

    if from_file:
        with open(filename, "rb") as f:
            extracted_elements = pdf.extractable_elements(file=f)
    else:
        extracted_elements = pdf.extractable_elements(filename=filename)

    pdf_text_extractable = any(
        isinstance(el, Text) and el.text.strip()
        for page_elements in extracted_elements
        for el in page_elements
    )

    assert pdf_text_extractable is expected

    if from_file:
        with open(filename, "rb") as f:
            assert pdf.pdf_has_extractable_text(file=f) is expected
    else:
        assert pdf.pdf_has_extractable_text(filename=filename) is expected


@pytest.mark.parametrize(
    ("pdf_text_extractable", "infer_table_structure"),
    [
        (True, True),
        (False, True),
        (True, False),
        (False, False),
    ],
)
def test_determine_pdf_or_image_fast_strategy(pdf_text_extractable, infer_table_structure):
    strategy = strategies.determine_pdf_or_image_strategy(
        strategy=PartitionStrategy.FAST,
        pdf_text_extractable=pdf_text_extractable,
        infer_table_structure=infer_table_structure,
    )
    assert strategy == PartitionStrategy.FAST


@pytest.mark.parametrize(
    (
        "pdf_text_extractable",
        "infer_table_structure",
        "extract_images_in_pdf",
        "extract_image_block_types",
        "expected",
    ),
    [
        (True, True, True, ["Image"], PartitionStrategy.HI_RES),
        (True, True, True, [], PartitionStrategy.HI_RES),
        (True, True, False, ["Image"], PartitionStrategy.HI_RES),
        (True, True, False, [], PartitionStrategy.HI_RES),
        (True, False, True, ["Image"], PartitionStrategy.HI_RES),
        (True, False, True, [], PartitionStrategy.HI_RES),
        (True, False, False, ["Image"], PartitionStrategy.HI_RES),
        (True, False, False, [], PartitionStrategy.FAST),
        (False, True, True, ["Image"], PartitionStrategy.HI_RES),
        (False, True, True, [], PartitionStrategy.HI_RES),
        (False, True, False, ["Image"], PartitionStrategy.HI_RES),
        (False, True, False, [], PartitionStrategy.HI_RES),
        (False, False, True, ["Image"], PartitionStrategy.HI_RES),
        (False, False, True, [], PartitionStrategy.HI_RES),
        (False, False, False, ["Image"], PartitionStrategy.HI_RES),
        (False, False, False, [], PartitionStrategy.OCR_ONLY),
    ],
)
def test_determine_pdf_auto_strategy(
    pdf_text_extractable,
    infer_table_structure,
    extract_images_in_pdf,
    extract_image_block_types,
    expected,
):
    strategy = strategies.determine_pdf_or_image_strategy(
        strategy=PartitionStrategy.AUTO,
        is_image=False,
        pdf_text_extractable=pdf_text_extractable,
        infer_table_structure=infer_table_structure,
        extract_images_in_pdf=extract_images_in_pdf,
        extract_image_block_types=extract_image_block_types,
    )
    assert strategy == expected


def test_determine_image_auto_strategy():
    strategy = strategies.determine_pdf_or_image_strategy(
        strategy=PartitionStrategy.AUTO,
        is_image=True,
    )
    assert strategy == PartitionStrategy.HI_RES


@pytest.mark.parametrize(
    ("strategy", "installed", "expected"),
    [
        (PartitionStrategy.AUTO, {"unstructured_inference", "unstructured_pytesseract"}, True),
        (PartitionStrategy.FAST, {"unstructured_inference", "unstructured_pytesseract"}, True),
        (PartitionStrategy.HI_RES, {"unstructured_inference", "unstructured_pytesseract"}, False),
        (PartitionStrategy.HI_RES, {"unstructured_inference"}, False),
        (PartitionStrategy.HI_RES, {"unstructured_pytesseract"}, False),
        (PartitionStrategy.HI_RES, set(), True),
        (PartitionStrategy.OCR_ONLY, {"unstructured_inference", "unstructured_pytesseract"}, False),
        (PartitionStrategy.OCR_ONLY, {"unstructured_pytesseract"}, False),
        (PartitionStrategy.OCR_ONLY, {"unstructured_inference"}, True),
    ],
)
def test_pdf_strategy_can_resolve_to_fast(monkeypatch, strategy, installed, expected):
    monkeypatch.setattr(strategies, "dependency_exists", lambda dep: dep in installed)

    assert strategies.pdf_strategy_can_resolve_to_fast(strategy) is expected
    resolved = strategies.determine_pdf_or_image_strategy(strategy, pdf_text_extractable=True)
    assert (resolved == PartitionStrategy.FAST) is expected


@pytest.mark.parametrize(
    ("ocr_agent", "installed", "expected_strategy", "expected_can_fast"),
    [
        (
            OCR_AGENT_PADDLE,
            {"paddle", "unstructured_paddleocr"},
            PartitionStrategy.OCR_ONLY,
            False,
        ),
        (
            OCR_AGENT_PADDLE,
            {"unstructured_pytesseract"},
            PartitionStrategy.FAST,
            True,
        ),
        (
            OCR_AGENT_GOOGLEVISION,
            {"google.cloud.vision"},
            PartitionStrategy.OCR_ONLY,
            False,
        ),
        (
            "",
            {"unstructured_pytesseract"},
            PartitionStrategy.OCR_ONLY,
            False,
        ),
    ],
)
def test_determine_strategy_checks_configured_ocr_agent_dependencies(
    monkeypatch, ocr_agent, installed, expected_strategy, expected_can_fast
):
    monkeypatch.setenv("OCR_AGENT", ocr_agent)
    monkeypatch.setattr(strategies, "dependency_exists", lambda dep: dep in installed)

    assert (
        strategies.pdf_strategy_can_resolve_to_fast(PartitionStrategy.OCR_ONLY) is expected_can_fast
    )
    resolved = strategies.determine_pdf_or_image_strategy(
        PartitionStrategy.OCR_ONLY,
        pdf_text_extractable=True,
    )
    assert resolved == expected_strategy


@pytest.mark.parametrize("strategy", [PartitionStrategy.FAST, PartitionStrategy.AUTO])
def test_fast_does_not_probe_ocr_dependencies(monkeypatch, mocker, strategy):
    monkeypatch.setenv("OCR_AGENT", "not_allowed.Agent")
    probe = mocker.patch.object(strategies, "dependency_exists")

    assert strategies.pdf_strategy_can_resolve_to_fast(strategy)
    assert (
        strategies.determine_pdf_or_image_strategy(strategy, pdf_text_extractable=True)
        == PartitionStrategy.FAST
    )
    probe.assert_not_called()


def test_fast_rejects_unextractable_pdf_without_processing_dependencies(monkeypatch):
    monkeypatch.setenv("OCR_AGENT", "not_allowed.Agent")
    monkeypatch.setattr(strategies, "dependency_exists", lambda dep: False)

    with pytest.raises(ValueError, match="text of the PDF is not extractable"):
        strategies.determine_pdf_or_image_strategy(PartitionStrategy.FAST)


@pytest.mark.parametrize("installed", ["unstructured_inference", "unstructured_pytesseract"])
def test_fast_keeps_blank_pdf_when_a_processing_dependency_is_available(monkeypatch, installed):
    monkeypatch.setenv("OCR_AGENT", "not_allowed.Agent")
    monkeypatch.setattr(strategies, "dependency_exists", lambda dep: dep == installed)

    assert (
        strategies.determine_pdf_or_image_strategy(PartitionStrategy.FAST) == PartitionStrategy.FAST
    )


@pytest.mark.parametrize("explicit", [True, False])
def test_unlisted_agent_is_rejected_before_import(monkeypatch, mocker, explicit):
    agent = "not_allowed.Agent"
    monkeypatch.setenv("OCR_AGENT", agent)
    probe = mocker.patch.object(strategies, "dependency_exists")

    for select in (
        strategies.pdf_strategy_can_resolve_to_fast,
        strategies.determine_pdf_or_image_strategy,
    ):
        with pytest.raises(ValueError, match="whitelisted module"):
            select(PartitionStrategy.OCR_ONLY, ocr_agent=agent if explicit else None)
    probe.assert_not_called()


@pytest.mark.parametrize("missing", ["google", "google.cloud"])
def test_google_vision_falls_back_when_parent_package_is_missing(monkeypatch, missing):
    strategies.dependency_exists.cache_clear()
    try:
        with monkeypatch.context() as isolated:
            for name in ("google", "google.cloud", "google.cloud.vision"):
                isolated.delitem(sys.modules, name, raising=False)
            if missing == "google.cloud":
                google = ModuleType("google")
                google.__path__ = []
                isolated.setitem(sys.modules, "google", google)
            isolated.setattr(sys, "path", [])
            assert strategies.pdf_strategy_can_resolve_to_fast(
                PartitionStrategy.OCR_ONLY, ocr_agent=OCR_AGENT_GOOGLEVISION
            )
            resolved = strategies.determine_pdf_or_image_strategy(
                PartitionStrategy.OCR_ONLY,
                pdf_text_extractable=True,
                ocr_agent=OCR_AGENT_GOOGLEVISION,
            )
            assert resolved == PartitionStrategy.FAST
    finally:
        strategies.dependency_exists.cache_clear()
