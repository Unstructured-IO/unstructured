from __future__ import annotations

import contextlib
import copy
import enum
import functools
import inspect
import io
import os
import re
import struct
import tempfile
import warnings
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Generator, Iterator, NoReturn, Optional, Union, cast

import numpy as np
import wrapt
from pdfminer.layout import LTContainer, LTImage, LTItem, LTPage, LTTextBox, LTTextLineVertical
from pdfminer.pdfpage import PDFPage
from pdfminer.utils import open_filename
from pi_heif import register_heif_opener
from PIL import Image as PILImage
from PIL import ImageSequence, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import LimitReachedError
from pypdf.generic import ArrayObject, IndirectObject

from unstructured.chunking import add_chunking_strategy
from unstructured.cleaners.core import (
    clean_extra_whitespace_with_index_run,
    index_adjustment_after_clean_extra_whitespace,
)
from unstructured.documents.coordinates import PixelSpace, PointSpace
from unstructured.documents.elements import (
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    ElementType,
    Image,
    Link,
    ListItem,
    PageBreak,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.errors import (
    PageCountExceededError,
    UnprocessableEntityError,
    UnreadableImageError,
)
from unstructured.file_utils.model import FileType
from unstructured.logger import logger, trace_logger
from unstructured.nlp.patterns import PARAGRAPH_PATTERN
from unstructured.nlp.tokenize import batch_process_texts, split_into_batches
from unstructured.partition.common.common import (
    add_element_metadata,
    exactly_one,
    get_page_image_metadata,
    normalize_layout_element,
    ocr_data_to_elements,
    rewind_if_spooled,
)
from unstructured.partition.common.lang import (
    check_language_args,
    prepare_languages_for_tesseract,
    tesseract_to_paddle_language,
)
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.pdf_image.pdfminer_processing import (
    check_annotations_within_element,
    get_uris,
    get_widget_text_from_annots,
    get_words_from_obj,
    map_bbox_and_index,
)
from unstructured.partition.pdf_image.pdfminer_utils import (
    PagesToSkip,
    PDFMinerConfig,
    drop_offpage_text_lines,
    get_text_with_deduplication,
    open_pdfminer_pages_generator,
    overlaps_page,
    rect_to_bbox,
)
from unstructured.partition.pdf_image.table_text import table_text_in_row_order
from unstructured.partition.strategies import (
    determine_pdf_or_image_strategy,
    pdf_strategy_can_resolve_to_fast,
    require_ocr_agent,
    validate_strategy,
)
from unstructured.partition.text import (
    _element_from_text_with_nlp,
    _element_from_text_without_nlp,
    element_from_text,
)
from unstructured.partition.text_type import is_nlp_candidate
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import (
    OCR_AGENT_PADDLE,
    SORT_MODE_BASIC,
    SORT_MODE_DONT,
    SORT_MODE_XY_CUT,
    OCRMode,
    PartitionStrategy,
)
from unstructured.partition.utils.ocr_models.ocr_interface import OCRAgent
from unstructured.partition.utils.progress import (
    STAGE_OCR,
    STAGE_TEXT,
    ProgressCallback,
    progress_requested,
    report_page_progress,
)
from unstructured.partition.utils.sorting import coord_has_valid_points, sort_page_elements
from unstructured.telemetry import (
    mark_partition_ocr_used,
    partition_runtime_telemetry,
    set_partition_document_type,
    set_partition_strategy_used,
)
from unstructured.utils import first, requires_dependencies

if TYPE_CHECKING:
    from unstructured_inference.inference.layout import DocumentLayout
    from unstructured_inference.inference.layoutelement import LayoutElement


RE_MULTISPACE_INCLUDING_NEWLINES = re.compile(pattern=r"\s+", flags=re.DOTALL)
# Regex patterns for counting graphics and text operators in PDF content streams.
GRAPHICS_OPS_PATTERN = re.compile(
    rb"(?:^|(?<=\s))"
    rb"(?:m|l|c|v|y|h|re|S|s|f|F|f\*|B|B\*|b|b\*|n|W|W\*|cm|q|Q|Do|"
    rb"g|G|rg|RG|k|K|cs|CS|w|J|j|M|d|i|gs)"
    rb"(?=\s|$)",
    re.MULTILINE,
)
TEXT_OPS_PATTERN = re.compile(
    rb"(?:^|(?<=\s))" rb"(?:Tj|TJ|'|\"|Tf|Td|TD|Tm|T\*|BT|ET)" rb"(?=\s|$)",
    re.MULTILINE,
)
# 0 -> inspect every file. A small compressed file can still declare huge decoded
# content (CVE-2026-33123), so skipping small files is opt-in, not the default.
DEFAULT_MIN_FILE_SIZE_BYTES = 0
DEFAULT_MIN_RAW_STREAM_BYTES = 100_000  # 100 KB
# Per-page defense-in-depth caps against crafted content streams (CVE-2026-33123):
# a page exceeding either is treated as too complex (fail closed) instead of scanned.
DEFAULT_MAX_RAW_STREAM_BYTES = 50 * 1024 * 1024  # 50 MB decoded bytes per page
DEFAULT_MAX_CONTENT_STREAM_ARRAY_ENTRIES = 10_000  # array entries per page (pypdf's cap)
# Document-wide caps so total work is bounded by the function, not the page count (pages
# can share one array). Set far above any real document; exceeding them logs at warning.
DEFAULT_MAX_TOTAL_STREAM_BYTES = 1024 * 1024 * 1024  # 1 GB decoded bytes per document
DEFAULT_MAX_TOTAL_ARRAY_ENTRIES = 1_000_000  # array entries decoded per document


class PdfComplexity(enum.Enum):
    """Why PDFMiner text extraction should be avoided for a PDF."""

    VECTOR_HEAVY = "vector_heavy"
    """Graphics operators dominate a page's text operators, as in CAD drawings."""
    EXCEEDS_LIMITS = "exceeds_limits"
    """A page's content streams exceed the decoded-byte or array-entry caps."""


# increase the max pixels so high dpi values like 300 can still be under the PIL limit
PILImage.MAX_IMAGE_PIXELS = 5e8


@requires_dependencies("unstructured_inference")
def default_hi_res_model() -> str:
    # a light config for the hi res model; this is not defined as a constant so that no setting of
    # the default hi res model name is done on importing of this submodule; this allows (if user
    # prefers) for setting env after importing the sub module and changing the default model name

    from unstructured_inference.models.base import DEFAULT_MODEL

    return os.environ.get("UNSTRUCTURED_HI_RES_MODEL_NAME", DEFAULT_MODEL)


@partition_runtime_telemetry("pdf")
@apply_metadata(FileType.PDF)
@add_chunking_strategy
def partition_pdf(
    filename: Optional[str] = None,
    file: Optional[IO[bytes]] = None,
    include_page_breaks: bool = False,
    strategy: str = PartitionStrategy.AUTO,
    infer_table_structure: bool = False,
    ocr_languages: Optional[str] = None,  # changing to optional for deprecation
    languages: Optional[list[str]] = None,
    detect_language_per_element: bool = False,
    metadata_last_modified: Optional[str] = None,
    chunking_strategy: Optional[str] = None,  # used by decorator
    hi_res_model_name: Optional[str] = None,
    extract_images_in_pdf: bool = False,
    extract_image_block_types: Optional[list[str]] = None,
    extract_image_block_output_dir: Optional[str] = None,
    extract_image_block_to_payload: bool = False,
    starting_page_number: int = 1,
    extract_forms: bool = False,
    form_extraction_skip_tables: bool = True,
    password: Optional[str] = None,
    pdfminer_line_margin: Optional[float] = None,
    pdfminer_char_margin: Optional[float] = None,
    pdfminer_line_overlap: Optional[float] = None,
    pdfminer_word_margin: Optional[float] = 0.185,
    progress_callback: Optional[ProgressCallback] = None,
    show_progress: bool = False,
    **kwargs: Any,
) -> list[Element]:
    """Parses a pdf document into a list of interpreted elements.
    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object as bytes --> open(filename, "rb").
    strategy
        The strategy to use for partitioning the PDF. Valid strategies are "hi_res",
        "ocr_only", and "fast". When using the "hi_res" strategy, the function uses
        a layout detection model to identify document elements. When using the
        "ocr_only" strategy, partition_pdf simply extracts the text from the
        document using OCR and processes it. If the "fast" strategy is used, the text
        is extracted directly from the PDF. Fast groups near-vertical text runs separately
        from horizontal text, taking both page rotation and font writing mode into account.
        The default strategy `auto` uses `fast` when possible and falls back to `hi_res`.
    infer_table_structure
        Only applicable if `strategy=hi_res`.
        If True, any Table elements that are extracted will also have a metadata field
        named "text_as_html" where the table's text content is rendered into an html string.
        I.e., rows and cells are preserved.
        Whether True or False, the "text" field is always present in any Table element
        and is the text content of the table (no structure).
    languages
        The languages present in the document, for use in partitioning and/or OCR. To use a language
        with Tesseract, you'll first need to install the appropriate Tesseract language pack.
    metadata_last_modified
        The last modified date for the document.
    hi_res_model_name
        The layout detection model used when partitioning strategy is set to `hi_res`.
    extract_images_in_pdf
        Only applicable if `strategy=hi_res`.
        If True, any detected images will be saved in the path specified by
        'extract_image_block_output_dir' or stored as base64 encoded data within metadata fields.
        Deprecation Note: This parameter is marked for deprecation. Future versions will use
        'extract_image_block_types' for broader extraction capabilities.
    extract_image_block_types
        Only applicable if `strategy=hi_res`.
        Images of the element type(s) specified in this list (e.g., ["Image", "Table"]) will be
        saved in the path specified by 'extract_image_block_output_dir' or stored as base64
        encoded data within metadata fields.
    extract_image_block_to_payload
        Only applicable if `strategy=hi_res`.
        If True, images of the element type(s) defined in 'extract_image_block_types' will be
        encoded as base64 data and stored in two metadata fields: 'image_base64' and
        'image_mime_type'.
        This parameter facilitates the inclusion of element data directly within the payload,
        especially for web-based applications or APIs.
    extract_image_block_output_dir
        Only applicable if `strategy=hi_res` and `extract_image_block_to_payload=False`.
        The filesystem path for saving images of the element type(s)
        specified in 'extract_image_block_types'.
    extract_forms
        Whether the form extraction logic should be run
        (results in adding FormKeysValues elements to output).
    form_extraction_skip_tables
        Whether the form extraction logic should ignore regions designated as Tables.
    pdfminer_line_margin
        If two lines are close together they are considered to be part of the same paragraph.
        The margin is specified relative to the height of a line.
    pdfminer_char_margin
        If two characters are closer together than this margin they are considered part of
        the same line. The margin is specified relative to the width of the character.
    pdfminer_line_overlap
        If two characters have more overlap than this they are considered to be on the same line.
        The overlap is specified relative to the minimum height of both characters.
    pdfminer_word_margin
        If two characters on the same line are further apart than this margin then they are
        considered to be two separate words, and an intermediate space will be added for
        readability. The margin is specified relative to the width of the character.
    progress_callback
        Called with a `PartitionProgress` each time a page finishes, so a caller can show
        its own progress indicator for a long document. The `stage` is "text" while the text
        layer is read and "ocr" while rendered pages are run through OCR; `pages_done` counts
        from 1 within the stage and `total_pages` is the page count when it is known. Off by
        default. Callback failures are logged and disable that callback for the stage;
        extraction continues.
    show_progress
        If True, a `tqdm` progress bar is drawn on stderr for each stage. Off by default.
        Progress-bar failures are logged and do not interrupt extraction.
    """

    exactly_one(filename=filename, file=file)

    languages = check_language_args(languages or [], ocr_languages)
    return partition_pdf_or_image(
        filename=filename,
        file=file,
        include_page_breaks=include_page_breaks,
        strategy=strategy,
        infer_table_structure=infer_table_structure,
        languages=languages,
        detect_language_per_element=detect_language_per_element,
        metadata_last_modified=metadata_last_modified,
        hi_res_model_name=hi_res_model_name,
        extract_images_in_pdf=extract_images_in_pdf,
        extract_image_block_types=extract_image_block_types,
        extract_image_block_output_dir=extract_image_block_output_dir,
        extract_image_block_to_payload=extract_image_block_to_payload,
        starting_page_number=starting_page_number,
        extract_forms=extract_forms,
        form_extraction_skip_tables=form_extraction_skip_tables,
        password=password,
        pdfminer_line_margin=pdfminer_line_margin,
        pdfminer_char_margin=pdfminer_char_margin,
        pdfminer_line_overlap=pdfminer_line_overlap,
        pdfminer_word_margin=pdfminer_word_margin,
        progress_callback=progress_callback,
        show_progress=show_progress,
        **kwargs,
    )


def partition_pdf_or_image(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    is_image: bool = False,
    include_page_breaks: bool = False,
    strategy: str = PartitionStrategy.AUTO,
    infer_table_structure: bool = False,
    languages: Optional[list[str]] = None,
    detect_language_per_element: bool = False,
    metadata_last_modified: Optional[str] = None,
    hi_res_model_name: Optional[str] = None,
    extract_images_in_pdf: bool = False,
    extract_image_block_types: Optional[list[str]] = None,
    extract_image_block_output_dir: Optional[str] = None,
    extract_image_block_to_payload: bool = False,
    starting_page_number: int = 1,
    extract_forms: bool = False,
    form_extraction_skip_tables: bool = True,
    password: Optional[str] = None,
    pdfminer_line_margin: Optional[float] = None,
    pdfminer_char_margin: Optional[float] = None,
    pdfminer_line_overlap: Optional[float] = None,
    pdfminer_word_margin: Optional[float] = 0.185,
    ocr_agent: Optional[str] = None,
    table_ocr_agent: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
    show_progress: bool = False,
    **kwargs: Any,
) -> list[Element]:
    """Parses a pdf or image document into a list of interpreted elements."""
    # TODO(alan): Extract information about the filetype to be processed from the template
    # route. Decoding the routing should probably be handled by a single function designed for
    # that task so as routing design changes, those changes are implemented in a single
    # function.

    # init ability to process .heic files
    register_heif_opener()

    validate_strategy(strategy, is_image)
    if ocr_agent is None and strategy != PartitionStrategy.FAST:
        ocr_agent = OCRAgent.get_configured_ocr_agent_module()

    last_modified = get_last_modified_date(filename) if filename else None
    pdfminer_config = PDFMinerConfig(
        line_margin=pdfminer_line_margin,
        char_margin=pdfminer_char_margin,
        line_overlap=pdfminer_line_overlap,
        word_margin=pdfminer_word_margin,
    )

    extracted_elements: list[list[Element]] = []
    pdf_text_extractable = False
    pages_to_skip: Optional[PagesToSkip] = None

    # -- the page count is only read when someone is listening for progress, so the default
    # -- path does not pay for a second parse of the document.
    progress_total_pages: Optional[int] = None
    if not is_image and progress_requested(progress_callback, show_progress):
        progress_total_pages = _count_pdf_pages_for_progress(filename=filename, file=file)

    if not is_image:
        # -- fast reads text only through PDFMiner, so a vector-heavy PDF is still extracted
        # -- and a PDF over the decoding limits is rejected rather than returned empty.
        complexity, pages_to_skip = _scan_pdf_complexity(filename=filename, file=file)
        if complexity is PdfComplexity.EXCEEDS_LIMITS and strategy == PartitionStrategy.FAST:
            raise UnprocessableEntityError(
                "PDF content streams exceed the decoding limits for text extraction, and the"
                " fast strategy has no other way to read the document's text."
            )
        try:
            if complexity is not None and strategy != PartitionStrategy.FAST:
                logger.info(
                    "PDF is too complex for text extraction based on heuristic checks. "
                    "Skipping PDFMiner text extraction."
                )

            elif pdf_strategy_can_resolve_to_fast(strategy, ocr_agent=ocr_agent):
                extracted_elements = extractable_elements(
                    filename=filename,
                    file=rewind_if_spooled(file),
                    languages=languages,
                    metadata_last_modified=metadata_last_modified or last_modified,
                    starting_page_number=starting_page_number,
                    password=password,
                    pdfminer_config=pdfminer_config,
                    progress_callback=progress_callback,
                    show_progress=show_progress,
                    progress_total_pages=progress_total_pages,
                    **kwargs,
                )
                pdf_text_extractable = any(
                    _has_text_element(page_elements) for page_elements in extracted_elements
                )
            else:
                pdf_text_extractable = pdf_has_extractable_text(
                    filename=filename,
                    file=rewind_if_spooled(file),
                    languages=languages,
                    metadata_last_modified=metadata_last_modified or last_modified,
                    starting_page_number=starting_page_number,
                    password=password,
                    pdfminer_config=pdfminer_config,
                    **kwargs,
                )
        except Exception as e:
            logger.debug(e)
            logger.info("PDF text extraction failed, skip text extraction...")

    strategy = determine_pdf_or_image_strategy(
        strategy,
        is_image=is_image,
        pdf_text_extractable=pdf_text_extractable,
        infer_table_structure=infer_table_structure,
        extract_images_in_pdf=extract_images_in_pdf,
        extract_image_block_types=extract_image_block_types,
        ocr_agent=ocr_agent,
    )
    set_partition_strategy_used(strategy)

    if strategy == PartitionStrategy.HI_RES and pages_to_skip is not None:
        # -- a PDF with a vector-heavy page is given a strategy as if it had no text layer, but
        # -- hi_res uses that layer page by page, so the other pages can keep theirs.
        logger.info(
            f"Only {len(pages_to_skip.indexes)} PDF page(s) are too complex. "
            "Extracting text with PDFMiner from the others."
        )
        try:
            pdf_text_extractable = pdf_has_extractable_text(
                filename=filename,
                file=rewind_if_spooled(file),
                languages=languages,
                metadata_last_modified=metadata_last_modified or last_modified,
                starting_page_number=starting_page_number,
                password=password,
                pdfminer_config=pdfminer_config,
                skip_pages=pages_to_skip,
                **kwargs,
            )
        except Exception as e:
            logger.debug(e)
            logger.info("PDF text extraction failed, skip text extraction...")

    if is_image:
        # -- hi_res decodes every frame of the image; the other strategies use only the first --
        check_image_max_pixels_exceeded(
            filename=filename, file=file, all_frames=strategy == PartitionStrategy.HI_RES
        )
        _raise_if_image_cannot_be_decoded(
            filename=filename,
            file=file,
            all_frames=strategy == PartitionStrategy.HI_RES,
        )

    if file is not None:
        file.seek(0)

    if languages is None:
        logger.warning("No languages specified, defaulting to English.")
        languages = ["eng"]
    ocr_languages = prepare_languages_for_tesseract(languages)

    if strategy == PartitionStrategy.HI_RES:
        # NOTE(robinson): Catches a UserWarning that occurs when detection is called
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return _partition_pdf_or_image_local(
                filename=filename,
                file=rewind_if_spooled(file),
                is_image=is_image,
                infer_table_structure=infer_table_structure,
                include_page_breaks=include_page_breaks,
                languages=languages,
                ocr_languages=ocr_languages,
                metadata_last_modified=metadata_last_modified or last_modified,
                hi_res_model_name=hi_res_model_name,
                pdf_text_extractable=pdf_text_extractable,
                pdfminer_skip_pages=pages_to_skip,
                extract_images_in_pdf=extract_images_in_pdf,
                extract_image_block_types=extract_image_block_types,
                extract_image_block_output_dir=extract_image_block_output_dir,
                extract_image_block_to_payload=extract_image_block_to_payload,
                starting_page_number=starting_page_number,
                extract_forms=extract_forms,
                form_extraction_skip_tables=form_extraction_skip_tables,
                password=password,
                pdfminer_config=pdfminer_config,
                ocr_agent=ocr_agent,
                table_ocr_agent=table_ocr_agent,
                progress_callback=progress_callback,
                show_progress=show_progress,
                **kwargs,
            )
            # NOTE(crag): do not call _process_uncategorized_text_elements here, because
            # extracted elements (which are text blocks outside of OD-determined blocks)
            # are likely not Titles and should not be identified as such.

    elif strategy == PartitionStrategy.FAST:
        return _partition_pdf_with_pdfparser(
            extracted_elements=extracted_elements,
            include_page_breaks=include_page_breaks,
            **kwargs,
        )

    elif strategy == PartitionStrategy.OCR_ONLY:
        # NOTE(robinson): Catches file conversion warnings when running with PDFs
        with warnings.catch_warnings():
            elements = _partition_pdf_or_image_with_ocr(
                filename=filename,
                file=file,
                include_page_breaks=include_page_breaks,
                languages=languages,
                ocr_agent=ocr_agent,
                ocr_languages=ocr_languages,
                is_image=is_image,
                metadata_last_modified=metadata_last_modified or last_modified,
                starting_page_number=starting_page_number,
                password=password,
                progress_callback=progress_callback,
                show_progress=show_progress,
                progress_total_pages=progress_total_pages,
                **kwargs,
            )
            return _process_uncategorized_text_elements(elements)

    raise ValueError(f"Unsupported partitioning strategy: {strategy}")


def extractable_elements(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    languages: Optional[list[str]] = None,
    metadata_last_modified: Optional[str] = None,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    **kwargs: Any,
) -> list[list[Element]]:
    if isinstance(file, bytes):
        file = io.BytesIO(file)
    return _partition_pdf_with_pdfminer(
        filename=filename,
        file=file,
        languages=languages,
        metadata_last_modified=metadata_last_modified,
        starting_page_number=starting_page_number,
        password=password,
        pdfminer_config=pdfminer_config,
        **kwargs,
    )


def pdf_has_extractable_text(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    languages: Optional[list[str]] = None,
    metadata_last_modified: Optional[str] = None,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    skip_pages: Optional[PagesToSkip] = None,
    **kwargs: Any,
) -> bool:
    """True when `extractable_elements()` would return a `Text` element with non-whitespace text.

    Pages are read only up to the first one with text, so the answer costs a single page for most
    documents with a text layer, while a document without one is read in full. The pages in
    `skip_pages` are not read and count as having no text.
    """
    if isinstance(file, bytes):
        file = io.BytesIO(file)
    exactly_one(filename=filename, file=file)
    with open_filename(filename, "rb") if filename else contextlib.nullcontext(file) as fp:
        return _pdfminer_pages_have_text(
            fp=cast(IO[bytes], fp),
            filename=filename,
            languages=languages,
            metadata_last_modified=metadata_last_modified,
            starting_page_number=starting_page_number,
            password=password,
            pdfminer_config=pdfminer_config,
            skip_pages=skip_pages,
            **kwargs,
        )


def _partition_pdf_with_pdfminer(
    filename: str,
    file: Optional[IO[bytes]],
    metadata_last_modified: Optional[str],
    languages: Optional[list[str]] = None,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    **kwargs: Any,
) -> list[list[Element]]:
    """Partitions a PDF using PDFMiner instead of using a layoutmodel. Used for faster
    processing or detectron2 is not available.

    Implementation is based on the `extract_text` implementation in pdfminer.six, but
    modified to support tracking page numbers and working with file-like objects.

    ref: https://github.com/pdfminer/pdfminer.six/blob/master/pdfminer/high_level.py
    """

    exactly_one(filename=filename, file=file)
    if filename:
        with open_filename(filename, "rb") as fp:
            fp = cast(IO[bytes], fp)
            elements = _process_pdfminer_pages(
                fp=fp,
                filename=filename,
                languages=languages,
                metadata_last_modified=metadata_last_modified,
                starting_page_number=starting_page_number,
                password=password,
                pdfminer_config=pdfminer_config,
                **kwargs,
            )

    elif file:
        elements = _process_pdfminer_pages(
            fp=file,
            filename=filename,
            languages=languages,
            metadata_last_modified=metadata_last_modified,
            starting_page_number=starting_page_number,
            password=password,
            pdfminer_config=pdfminer_config,
            **kwargs,
        )

    return elements


@requires_dependencies("pdfminer")
def _process_pdfminer_pages(
    fp: IO[bytes],
    filename: str,
    metadata_last_modified: Optional[str],
    languages: Optional[list[str]] = None,
    annotation_threshold: Optional[float] = env_config.PDF_ANNOTATION_THRESHOLD,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    progress_callback: Optional[ProgressCallback] = None,
    show_progress: bool = False,
    progress_total_pages: Optional[int] = None,
    **kwargs,
) -> list[list[Element]]:
    """Uses PDFMiner to split a document into pages and process them."""

    elements: list[list[Element]] = []
    with report_page_progress(
        STAGE_TEXT, progress_total_pages, progress_callback, show_progress
    ) as reporter:
        for page_number, (page, page_layout) in enumerate(
            open_pdfminer_pages_generator(
                fp, password=password, pdfminer_config=pdfminer_config, auto_detect_vertical=True
            ),
            start=starting_page_number,
        ):
            elements.append(
                _pdfminer_page_elements(
                    page,
                    page_layout,
                    page_number=page_number,
                    filename=filename,
                    metadata_last_modified=metadata_last_modified,
                    languages=languages,
                    annotation_threshold=annotation_threshold,
                    pdfminer_config=pdfminer_config,
                )
            )
            if reporter:
                reporter.page_done()
    return elements


@requires_dependencies("pdfminer")
def _pdfminer_pages_have_text(
    fp: IO[bytes],
    filename: str,
    metadata_last_modified: Optional[str],
    languages: Optional[list[str]] = None,
    annotation_threshold: Optional[float] = env_config.PDF_ANNOTATION_THRESHOLD,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    skip_pages: Optional[PagesToSkip] = None,
    **kwargs,
) -> bool:
    """True when any page has a `Text` element with non-whitespace text.

    Each page is built exactly as `_process_pdfminer_pages()` builds it, and no page after the
    first one with text is read.
    """

    for page_number, (page, page_layout) in enumerate(
        open_pdfminer_pages_generator(
            fp, password=password, pdfminer_config=pdfminer_config, skip_pages=skip_pages
        ),
        start=starting_page_number,
    ):
        page_elements = _pdfminer_page_elements(
            page,
            page_layout,
            page_number=page_number,
            filename=filename,
            metadata_last_modified=metadata_last_modified,
            languages=languages,
            annotation_threshold=annotation_threshold,
            pdfminer_config=pdfminer_config,
        )
        if _has_text_element(page_elements):
            return True
    return False


def _has_text_element(elements: list[Element]) -> bool:
    return any(isinstance(el, Text) and el.text.strip() for el in elements)


def _pdfminer_page_elements(
    page: PDFPage,
    page_layout: LTPage,
    page_number: int,
    filename: str,
    metadata_last_modified: Optional[str],
    languages: Optional[list[str]],
    annotation_threshold: Optional[float],
    pdfminer_config: Optional[PDFMinerConfig] = None,
) -> list[Element]:
    """Builds the elements of one page from its pdfminer page and layout."""
    width, height = page_layout.width, page_layout.height

    page_elements: list[Element] = []
    text_records: list[
        tuple[
            str,
            tuple[tuple[float, float], ...],
            list[Link],
        ]
    ] = []
    annotation_list = []

    coordinate_system = PixelSpace(
        width=width,
        height=height,
    )
    if page.annots:
        annotation_list = get_uris(page.annots, height, coordinate_system, page_number)

    for obj in page_layout:
        if not overlaps_page(obj, page_layout):
            continue
        obj = drop_offpage_text_lines(obj, page_layout, pdfminer_config)
        x1, y1, x2, y2 = rect_to_bbox(obj.bbox, height)
        bbox = (x1, y1, x2, y2)

        urls_metadata: list[dict[str, Any]] = []

        if len(annotation_list) > 0 and isinstance(obj, LTTextBox):
            annotations_within_element = check_annotations_within_element(
                annotation_list,
                bbox,
                page_number,
                annotation_threshold,
            )
            if annotations_within_element:
                _, words = get_words_from_obj(obj, height)
                for annot in annotations_within_element:
                    urls_metadata.append(map_bbox_and_index(words, annot))

        if hasattr(obj, "get_text"):
            # Use deduplication to handle fake bold text (characters rendered twice)
            _text_snippets: list[str] = [
                get_text_with_deduplication(obj, env_config.PDF_CHAR_DUPLICATE_THRESHOLD)
            ]
        else:
            _text = _extract_text(obj)
            _text_snippets = re.split(PARAGRAPH_PATTERN, _text)

        for _text in _text_snippets:
            _text, moved_indices = clean_extra_whitespace_with_index_run(_text)
            if _text.strip():
                points = ((x1, y1), (x1, y2), (x2, y2), (x2, y1))
                # Build links now: overlapping text boxes can share an annotation dict, and
                # `map_bbox_and_index` overwrites it when the next box is processed.
                links = _get_links_from_urls_metadata(urls_metadata, moved_indices)
                text_records.append((_text, points, links))

    # Resolve conclusive non-NLP categories before batching so headers, footers, lists,
    # addresses, emails, and numeric text never enter the spaCy pipeline.
    classified_elements = [
        _element_from_text_without_nlp(
            text,
            coordinates=points,
            coordinate_system=coordinate_system,
        )
        for text, points, _ in text_records
    ]
    nlp_record_indices = [
        index for index, element in enumerate(classified_elements) if element is None
    ]

    # Keep contexts page-scoped and bounded so returned spaCy Docs are released on dense pages.
    for batch in split_into_batches([text_records[index][0] for index in nlp_record_indices]):
        batch_indices = nlp_record_indices[batch.start : batch.stop]
        batch_texts = (text_records[index][0] for index in batch_indices)
        with batch_process_texts(text for text in batch_texts if is_nlp_candidate(text)):
            for index in batch_indices:
                _text, points, _ = text_records[index]
                classified_elements[index] = _element_from_text_with_nlp(
                    _text,
                    coordinates=points,
                    coordinate_system=coordinate_system,
                )

    # Attach metadata in original PDFMiner order after every record has been classified.
    for text_record, element in zip(text_records, classified_elements, strict=True):
        if element is None:
            raise AssertionError("PDFMiner text record was not classified")
        _, points, links = text_record
        coordinates_metadata = CoordinatesMetadata(
            points=points,
            system=coordinate_system,
        )

        element.metadata = ElementMetadata(
            filename=filename,
            page_number=page_number,
            coordinates=coordinates_metadata,
            last_modified=metadata_last_modified,
            links=links,
            languages=languages,
        )
        element.metadata.detection_origin = "pdfminer"
        page_elements.append(element)

    # Filled AcroForm field values live in widget annotations rather than the page
    # content stream, so pdfminer's layout pass misses them; recover them here.
    widget_list = get_widget_text_from_annots(page.annots, height) if page.annots else []
    for widget in widget_list:
        wx1, wy1, wx2, wy2 = widget["bbox"]
        points = ((wx1, wy1), (wx1, wy2), (wx2, wy2), (wx2, wy1))
        element = element_from_text(
            widget["text"],
            coordinates=points,
            coordinate_system=coordinate_system,
        )
        element.metadata = ElementMetadata(
            filename=filename,
            page_number=page_number,
            coordinates=CoordinatesMetadata(points=points, system=coordinate_system),
            last_modified=metadata_last_modified,
            languages=languages,
        )
        element.metadata.detection_origin = "pdfminer"
        page_elements.append(element)

    return _combine_list_elements(page_elements, coordinate_system)


def _get_pdf_page_number(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
) -> int:
    if file:
        number_of_pages = PdfReader(file).get_num_pages()
        file.seek(0)
    elif filename:
        number_of_pages = PdfReader(filename).get_num_pages()
    else:
        raise ValueError("Either 'file' or 'filename' must be provided.")
    return number_of_pages


def _count_pdf_pages_for_progress(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
) -> Optional[int]:
    """The document's page count for progress totals, or None when it cannot be read.

    Progress reporting must never make partitioning fail, so a document pypdf cannot open
    simply reports without a total.
    """
    try:
        if isinstance(file, bytes):
            return PdfReader(io.BytesIO(file)).get_num_pages()
        return _get_pdf_page_number(filename=filename, file=file)
    except Exception as e:
        logger.debug("Could not count PDF pages for progress reporting: %s", e)
        return None


def check_pdf_hi_res_max_pages_exceeded(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    pdf_hi_res_max_pages: int = None,
) -> None:
    """Checks whether PDF exceeds pdf_hi_res_max_pages limit."""
    if pdf_hi_res_max_pages:
        document_pages = _get_pdf_page_number(filename=filename, file=file)
        if document_pages > pdf_hi_res_max_pages:
            raise PageCountExceededError(
                document_pages=document_pages, pdf_hi_res_max_pages=pdf_hi_res_max_pages
            )


def _raise_if_image_cannot_be_decoded(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    all_frames: bool = False,
) -> None:
    """Raise `UnreadableImageError` when the image cannot be opened or decoded.

    A truncated file, an unidentified image, and a damaged PNG (`SyntaxError`) are unreadable.
    Other errors, including a missing OCR install, are left to the caller. `file` is left open
    at the position it had.
    """
    if isinstance(file, bytes):
        file = io.BytesIO(file)
    start = file.tell() if file is not None else 0
    try:
        with PILImage.open(file if file is not None else filename) as image:
            image.load()
            # -- hi_res decodes every frame; other strategies use only the first --
            if all_frames:
                for frame in range(1, getattr(image, "n_frames", 1)):
                    image.seek(frame)
                    image.load()
    except (UnidentifiedImageError, SyntaxError, OSError) as e:
        _raise_unreadable_image(e)
    finally:
        if file is not None:
            file.seek(start)


def _raise_unreadable_image(error: BaseException) -> NoReturn:
    """Raise `UnreadableImageError` for image corruption, and re-raise any other error.

    A truncated file, a broken PNG, and an unidentified image are unreadable. A missing file,
    a permission error, and a pixel-limit rejection are not.
    """
    if isinstance(error, UnreadableImageError):
        raise error
    if isinstance(error, (UnidentifiedImageError, SyntaxError)):
        raise UnreadableImageError(str(error)) from error
    message = str(error).lower()
    if isinstance(error, OSError) and any(
        token in message for token in ("truncated", "broken", "cannot identify")
    ):
        raise UnreadableImageError(str(error)) from error
    raise error


def check_image_max_pixels_exceeded(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    all_frames: bool = True,
) -> None:
    """Raise `UnprocessableEntityError` when the image decodes to over `IMAGE_MAX_TOTAL_PIXELS`.

    hi_res decodes each frame of a multi-frame image to RGB and holds every frame at once, but blank
    frames compress to almost nothing, so a few-KB file can decode to GB. Without `all_frames`
    only the first frame is charged, its size read from the image header by `Image.open()`. With
    it every frame is charged, sized by `_iter_frame_runs()` without decoding any frame. The work
    is bounded by the frames physically in the file, not by a frame count the file declares.

    This bounds the pixels partitioning will decode, not the memory of the process: a native
    decoder may still allocate while opening the file (e.g. libwebp's canvas), as it does without
    this check.

    `file` is left open, at the position it had, whether the image is admitted, rejected or fails
    to be read.
    """
    max_pixels = env_config.IMAGE_MAX_TOTAL_PIXELS
    if isinstance(file, bytes):
        file = io.BytesIO(file)
    start = file.tell() if file is not None else 0

    def raise_limit_exceeded(n_frames: int, total_pixels: int) -> NoReturn:
        raise UnprocessableEntityError(
            f"Image exceeds the maximum of {max_pixels:,} pixels summed across its frames"
            f" (IMAGE_MAX_TOTAL_PIXELS): its first {n_frames:,} frame(s) hold {total_pixels:,}"
            f" pixels."
        )

    try:
        with (
            PILImage.open(file if file is not None else filename) as image,
            contextlib.ExitStack() as stack,
        ):
            source = file if file is not None else filename
            runs = (
                stack.enter_context(contextlib.closing(_iter_frame_runs(image, source)))
                if all_frames
                else iter([(1, image.size)])
            )
            n_seen, total_pixels = 0, 0
            for n_frames, (width, height) in runs:
                frame_pixels = width * height
                if frame_pixels and total_pixels + n_frames * frame_pixels > max_pixels:
                    # -- the frame of this run that takes the total past the limit --
                    n_over = (max_pixels - total_pixels) // frame_pixels + 1
                    raise_limit_exceeded(n_seen + n_over, total_pixels + n_over * frame_pixels)
                n_seen += n_frames
                total_pixels += n_frames * frame_pixels
    except PILImage.DecompressionBombError as e:
        # -- PIL refuses a single frame over twice `MAX_IMAGE_PIXELS` at open or seek --
        raise UnprocessableEntityError(f"Image has too many pixels: {e}") from e
    except UnidentifiedImageError:
        # -- not an image PIL can read; nothing will decode it, so leave the error to the caller --
        return
    except (SyntaxError, OSError) as e:
        # -- a truncated or damaged image can fail while it is opened or while frames are scanned --
        _raise_unreadable_image(e)
    finally:
        if file is not None:
            file.seek(start)


def _iter_frame_runs(
    image: PILImage.Image, source: IO[bytes] | str
) -> Generator[tuple[int, tuple[int, int]], None, None]:
    """Generate `(n_frames, (width, height))` for each run of same-sized frames of `image`.

    Sizes are found without decoding any frame. A format's `seek()` can allocate or decode the
    frame it moves to (pi-heif allocates it; APNG and GIF load it), so frames are visited only
    where that is metadata-only:

    - TIFF and MPO frames can differ in size; their `seek()` only reads the frame's header (IFD or
      MP entry), so each frame is visited and is a run of one;
    - pi-heif reads the size of every image in a HEIF container when it opens it, one run each;
    - a GIF frame is decoded onto a canvas that grows to fit any frame extending past it, which
      Pillow's frame count does not see, so `_iter_gif_canvas_sizes()` reads each frame's
      descriptor from `source`. A stream is read from its start, as `Image.open()` reads it from
      offset 0 whatever its position;
    - the frames of other formats (e.g. APNG, animated WebP) are composited onto a canvas the size
      of the image, so they are one run of `n_frames` frames. `n_frames` can be a count the file
      merely declares (APNG's `acTL` allows 2^31), so it is never iterated.
    """
    if image.format in ("TIFF", "MPO"):
        for frame in ImageSequence.Iterator(image):
            yield 1, frame.size
        return
    if image.format == "HEIF" and (heif_file := getattr(image, "_heif_file", None)) is not None:
        for heif_image in heif_file:
            yield 1, heif_image.size
        return
    if image.format == "GIF":
        if isinstance(source, str):
            with open(source, "rb") as f:
                yield from ((1, size) for size in _iter_gif_canvas_sizes(f))
        else:
            source.seek(0)
            yield from ((1, size) for size in _iter_gif_canvas_sizes(source))
        return
    yield getattr(image, "n_frames", 1), image.size


def _iter_gif_canvas_sizes(file: IO[bytes]) -> Iterator[tuple[int, int]]:
    """Generate the canvas size each frame of the GIF in `file` is decoded at, decoding nothing.

    The canvas starts at the logical-screen size and, as Pillow decodes each frame, grows to fit
    the frame's descriptor (`left + width`, `top + height`). Color tables and LZW data are skipped
    by their lengths, and a byte that starts no block is skipped, as Pillow does, so the work is
    linear in the size of the file.
    """

    def skip_sub_blocks() -> None:
        while (size := file.read(1)) and size[0]:
            file.seek(size[0], io.SEEK_CUR)

    header = file.read(13)  # -- "GIF87a"/"GIF89a" and the logical screen descriptor --
    if len(header) < 13:
        return
    width, height = struct.unpack("<HH", header[6:10])
    if header[10] & 0x80:  # -- global color table --
        file.seek(3 << ((header[10] & 7) + 1), io.SEEK_CUR)

    n_frames = 0
    while (block := file.read(1)) and block != b";":
        if block == b"!":  # -- match Pillow's extension consumption, including empty blocks --
            label = file.read(1)
            size = file.read(1)
            initial = file.read(size[0]) if size else b""
            if label == b"\xfe":
                # -- comments end at the first empty block --
                if initial:
                    skip_sub_blocks()
            else:
                # -- Pillow always reads a further chain for non-comment extensions, even
                # -- when the initial block is empty. A first-frame NETSCAPE extension also
                # -- consumes a loop block before that chain. Do not mistake its bytes for
                # -- frame descriptors or a trailer. Only this <=255-byte block is retained. --
                if label == b"\xff" and n_frames == 0 and initial.startswith(b"NETSCAPE2.0"):
                    size = file.read(1)
                    if size:
                        file.read(size[0])
                skip_sub_blocks()
        elif block == b",":  # -- image descriptor: one frame --
            descriptor = file.read(9)
            if len(descriptor) < 9:
                return
            left, top, frame_width, frame_height = struct.unpack("<4H", descriptor[:8])
            width, height = max(width, left + frame_width), max(height, top + frame_height)
            if descriptor[8] & 0x80:  # -- local color table --
                file.seek(3 << ((descriptor[8] & 7) + 1), io.SEEK_CUR)
            file.read(1)  # -- LZW minimum code size --
            skip_sub_blocks()
            n_frames += 1
            yield width, height


def pdf_complexity(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    max_graphics_ops: int = 10_000,
    min_graphics_to_text_ratio: float = 20.0,
    min_file_size_bytes: int = DEFAULT_MIN_FILE_SIZE_BYTES,
    min_raw_stream_bytes: int = DEFAULT_MIN_RAW_STREAM_BYTES,
    max_raw_stream_bytes: int = DEFAULT_MAX_RAW_STREAM_BYTES,
    max_content_stream_array_entries: int = DEFAULT_MAX_CONTENT_STREAM_ARRAY_ENTRIES,
    max_total_stream_bytes: int = DEFAULT_MAX_TOTAL_STREAM_BYTES,
    max_total_array_entries: int = DEFAULT_MAX_TOTAL_ARRAY_ENTRIES,
) -> Optional[PdfComplexity]:
    """Return why PDFMiner text extraction should be avoided for a PDF, or None if it should not.

    `PdfComplexity.VECTOR_HEAVY` means a page is likely a complex vector drawing (e.g.,
    CAD/engineering docs) that would be extremely slow or produce garbage results with PDFMiner
    text extraction. `PdfComplexity.EXCEEDS_LIMITS` means a page's content streams exceed one
    of the ``max_*`` byte/entry caps below, a defense-in-depth against crafted content streams
    (CVE-2026-33123).

    Try to minimize overhead with early exits:
    1. Avoid overhead by skipping files smaller than min_file_size_bytes.
    2. For each page, decode the raw content stream bytes. Skip pages where the
       decoded stream is smaller than min_raw_stream_bytes.
    3. For large streams, regex to count graphics without parsing the stream.

    A page is vector-heavy on a high graphics-op count AND graphics-to-text ratio. A PDF that
    cannot be read is reported as None.

    Parameters
    ----------
    filename
        Path to a PDF file.
    file
        A file-like object or bytes.
    max_graphics_ops
        If any page exceeds this many graphics operators AND the graphics-to-text ratio
        exceeds `min_graphics_to_text_ratio`, the PDF is considered too complex.
    min_graphics_to_text_ratio
        Minimum ratio of graphics ops to text ops required (in conjunction with
        `max_graphics_ops`) to flag a page as too complex.
    min_file_size_bytes
        Skip the check entirely for files smaller than this. Default 0 (inspect every
        file); raising it trades safety for speed, since a small compressed file can
        still declare huge decoded content.
    min_raw_stream_bytes
        Skip operator counting for pages whose decoded content stream is smaller than
        this (default 100 KB). Small streams can't have enough operators to trigger
        the threshold.
    max_raw_stream_bytes
        Per-page decoded-byte cap (default 50 MB); a page over it is flagged too
        complex instead of scanned in full.
    max_content_stream_array_entries
        Per-page cap on ``/Contents`` array entries (default 10,000, matching pypdf);
        bounds an array of many empty streams.
    max_total_stream_bytes
        Document-wide decoded-byte cap (default 1 GB), so shared arrays can't scale work
        with page count. Set far above any real document; exceeding it logs at warning.
    max_total_array_entries
        Document-wide cap on array entries traversed (default 1,000,000), charged for
        every slot so non-stream entries count too. Exceeding it logs at warning.
    """
    complexity, _ = _scan_pdf_complexity(
        filename=filename,
        file=file,
        max_graphics_ops=max_graphics_ops,
        min_graphics_to_text_ratio=min_graphics_to_text_ratio,
        min_file_size_bytes=min_file_size_bytes,
        min_raw_stream_bytes=min_raw_stream_bytes,
        max_raw_stream_bytes=max_raw_stream_bytes,
        max_content_stream_array_entries=max_content_stream_array_entries,
        max_total_stream_bytes=max_total_stream_bytes,
        max_total_array_entries=max_total_array_entries,
    )
    return complexity


def _scan_pdf_complexity(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    max_graphics_ops: int = 10_000,
    min_graphics_to_text_ratio: float = 20.0,
    min_file_size_bytes: int = DEFAULT_MIN_FILE_SIZE_BYTES,
    min_raw_stream_bytes: int = DEFAULT_MIN_RAW_STREAM_BYTES,
    max_raw_stream_bytes: int = DEFAULT_MAX_RAW_STREAM_BYTES,
    max_content_stream_array_entries: int = DEFAULT_MAX_CONTENT_STREAM_ARRAY_ENTRIES,
    max_total_stream_bytes: int = DEFAULT_MAX_TOTAL_STREAM_BYTES,
    max_total_array_entries: int = DEFAULT_MAX_TOTAL_ARRAY_ENTRIES,
) -> tuple[Optional[PdfComplexity], Optional[PagesToSkip]]:
    """The result of `pdf_complexity()`, and the pages PDFMiner must skip to read the others.

    There are pages to skip only for a vector-heavy PDF whose every content stream was decoded
    within the limits, and only if some page is not vector-heavy. In every other case, including
    a scan cut short by a limit or an error, a complex PDF must not reach PDFMiner at all.
    """

    original_pos: Optional[int] = None
    # -- a vector-heavy page does not end the scan: every later page must still be checked
    # -- against the decoding limits, which take precedence. --
    vector_heavy_pages: set[int] = set()
    page_object_numbers: list[int] = []
    every_page_checked = True

    try:
        # Preserve file cursor position for file-like inputs
        if file is not None and not isinstance(file, bytes) and hasattr(file, "tell"):
            original_pos = file.tell()

        # Skip for small files
        if file is not None:
            if isinstance(file, bytes):
                file_size = len(file)
            else:
                file.seek(0, 2)
                file_size = file.tell()
                file.seek(original_pos or 0)
        elif filename:
            file_size = os.path.getsize(filename)
        else:
            return None, None

        if file_size < min_file_size_bytes:
            return None, None

        # Build reader
        if file is not None:
            if isinstance(file, bytes):
                reader = PdfReader(io.BytesIO(file))
            else:
                file.seek(0)
                reader = PdfReader(file)
        else:
            reader = PdfReader(filename)

        if not reader.pages:
            return None, None

        total_raw_bytes = 0
        total_array_entries = 0
        for page_index, page in enumerate(reader.pages):
            page_ref = getattr(page, "indirect_reference", None)
            if page_ref is None:
                every_page_checked = False
            else:
                page_object_numbers.append(page_ref.idnum)

            contents = page.get("/Contents")
            if contents is None:
                continue

            # DictionaryObject.get (unlike __getitem__) does not dereference, so an
            # indirect /Contents array would otherwise skip the array branch below.
            try:
                if hasattr(contents, "get_object"):
                    contents = contents.get_object()
            except Exception:
                every_page_checked = False
                continue

            # Decode raw stream bytes (cheap relative to full ContentStream parsing).
            raw_data: Union[bytes, bytearray] = b""
            if isinstance(contents, ArrayObject):
                # An array of many small streams is the crafted DoS shape
                # (CVE-2026-33123); bound both entry count and decoded bytes.
                if len(contents) > max_content_stream_array_entries:
                    logger.info(
                        f"Page {page_index + 1} /Contents array has {len(contents)} "
                        f"entries, exceeding the limit of "
                        f"{max_content_stream_array_entries}. "
                        "Flagging PDF as too complex for text extraction."
                    )
                    return PdfComplexity.EXCEEDS_LIMITS, None
                # Charge every slot up front (non-stream entries are traversed too),
                # so a shared non-stream array can't scale traversal with page count.
                total_array_entries += len(contents)
                if total_array_entries > max_total_array_entries:
                    logger.warning(
                        f"Content-stream array entries exceed {max_total_array_entries} "
                        f"by page {page_index + 1}. "
                        "Flagging PDF as too complex for text extraction."
                    )
                    return PdfComplexity.EXCEEDS_LIMITS, None
                # bytearray append is amortized O(1); `bytes +=` was O(n^2).
                accumulated = bytearray()
                for item in contents:
                    # Decode each stream in its own try: a bomb fails closed, but an
                    # otherwise-unreadable stream only skips itself, so the remaining
                    # streams on the page are still inspected and charged.
                    try:
                        obj = item.get_object() if isinstance(item, IndirectObject) else item
                        if not hasattr(obj, "get_data"):
                            every_page_checked = False
                            continue
                        chunk = obj.get_data()
                    except LimitReachedError:
                        logger.warning(
                            f"Page {page_index + 1} content stream exceeds pypdf's decode "
                            "limit. Flagging PDF as too complex for text extraction."
                        )
                        return PdfComplexity.EXCEEDS_LIMITS, None
                    except Exception:
                        every_page_checked = False
                        continue
                    total_raw_bytes += len(chunk)
                    if total_raw_bytes > max_total_stream_bytes:
                        logger.warning(
                            f"Decoded content streams exceed {max_total_stream_bytes} "
                            f"bytes by page {page_index + 1}. "
                            "Flagging PDF as too complex for text extraction."
                        )
                        return PdfComplexity.EXCEEDS_LIMITS, None
                    # Check before copying so an oversized stream is never
                    # accumulated into the buffer or regex-scanned.
                    if len(accumulated) + len(chunk) > max_raw_stream_bytes:
                        logger.info(
                            f"Page {page_index + 1} content stream exceeds "
                            f"{max_raw_stream_bytes} bytes. "
                            "Flagging PDF as too complex for text extraction."
                        )
                        return PdfComplexity.EXCEEDS_LIMITS, None
                    accumulated.extend(chunk)
                raw_data = accumulated
            elif hasattr(contents, "get_data"):
                try:
                    chunk = contents.get_data()
                except LimitReachedError:
                    logger.warning(
                        f"Page {page_index + 1} content stream exceeds pypdf's decode "
                        "limit. Flagging PDF as too complex for text extraction."
                    )
                    return PdfComplexity.EXCEEDS_LIMITS, None
                except Exception:
                    every_page_checked = False
                    continue
                total_raw_bytes += len(chunk)
                if total_raw_bytes > max_total_stream_bytes:
                    logger.warning(
                        f"Decoded content streams exceed {max_total_stream_bytes} "
                        f"bytes by page {page_index + 1}. "
                        "Flagging PDF as too complex for text extraction."
                    )
                    return PdfComplexity.EXCEEDS_LIMITS, None
                if len(chunk) > max_raw_stream_bytes:
                    logger.info(
                        f"Page {page_index + 1} content stream exceeds "
                        f"{max_raw_stream_bytes} bytes. "
                        "Flagging PDF as too complex for text extraction."
                    )
                    return PdfComplexity.EXCEEDS_LIMITS, None
                # No copy: the regexes accept bytes and this is not mutated.
                raw_data = chunk
            else:
                every_page_checked = False

            # Skip operator counting for small streams
            if len(raw_data) < min_raw_stream_bytes:
                continue

            # Count operators via finditer (not findall) to avoid allocating a match
            # list proportional to operator density.
            num_graphics_ops = sum(1 for _ in GRAPHICS_OPS_PATTERN.finditer(raw_data))

            # Early exit: if graphics ops don't even reach threshold, skip text counting
            if num_graphics_ops <= max_graphics_ops:
                continue

            num_text_ops = sum(1 for _ in TEXT_OPS_PATTERN.finditer(raw_data))
            ratio = num_graphics_ops / max(num_text_ops, 1)

            if ratio > min_graphics_to_text_ratio:
                logger.info(
                    f"Page {page_index + 1} has {num_graphics_ops} graphics ops, "
                    f"{num_text_ops} text ops (ratio: {ratio:.1f}). "
                    f"Exceeds thresholds (ops: {max_graphics_ops}, "
                    f"ratio: {min_graphics_to_text_ratio}). "
                    "Flagging page as too complex for text extraction."
                )
                vector_heavy_pages.add(page_index)

    except Exception as e:
        logger.debug(f"pdf_complexity check failed: {e}")
        every_page_checked = False

    finally:
        # Restore original cursor position for file-like inputs
        if (
            file is not None
            and not isinstance(file, bytes)
            and hasattr(file, "seek")
            and original_pos is not None
        ):
            file.seek(original_pos)

    if not vector_heavy_pages:
        return None, None
    if not every_page_checked or len(vector_heavy_pages) == len(page_object_numbers):
        return PdfComplexity.VECTOR_HEAVY, None
    return PdfComplexity.VECTOR_HEAVY, PagesToSkip(
        indexes=frozenset(vector_heavy_pages), page_object_numbers=tuple(page_object_numbers)
    )


def is_pdf_too_complex(
    filename: str = "",
    file: Optional[Union[bytes, IO[bytes]]] = None,
    max_graphics_ops: int = 10_000,
    min_graphics_to_text_ratio: float = 20.0,
    min_file_size_bytes: int = DEFAULT_MIN_FILE_SIZE_BYTES,
    min_raw_stream_bytes: int = DEFAULT_MIN_RAW_STREAM_BYTES,
    max_raw_stream_bytes: int = DEFAULT_MAX_RAW_STREAM_BYTES,
    max_content_stream_array_entries: int = DEFAULT_MAX_CONTENT_STREAM_ARRAY_ENTRIES,
    max_total_stream_bytes: int = DEFAULT_MAX_TOTAL_STREAM_BYTES,
    max_total_array_entries: int = DEFAULT_MAX_TOTAL_ARRAY_ENTRIES,
) -> bool:
    """Whether PDFMiner text extraction should be avoided for a PDF, for any reason.

    See `pdf_complexity` for the parameters and for which reason applies.
    """
    return (
        pdf_complexity(
            filename=filename,
            file=file,
            max_graphics_ops=max_graphics_ops,
            min_graphics_to_text_ratio=min_graphics_to_text_ratio,
            min_file_size_bytes=min_file_size_bytes,
            min_raw_stream_bytes=min_raw_stream_bytes,
            max_raw_stream_bytes=max_raw_stream_bytes,
            max_content_stream_array_entries=max_content_stream_array_entries,
            max_total_stream_bytes=max_total_stream_bytes,
            max_total_array_entries=max_total_array_entries,
        )
        is not None
    )


def _enable_detect_vertical_if_rotated(
    inferred_document_layout,
    pdfminer_config: Optional["PDFMinerConfig"],
) -> Optional["PDFMinerConfig"]:
    """Enable detect_vertical in pdfminer when the PDF has rotated pages."""
    if any((p.image_metadata or {}).get("pdf_rotation", 0) for p in inferred_document_layout.pages):
        pdfminer_config = pdfminer_config or PDFMinerConfig()
        pdfminer_config.detect_vertical = True

    return pdfminer_config


@functools.lru_cache(maxsize=1)
def _inference_reuses_page_images() -> bool:
    """Whether the installed unstructured-inference accepts pre-rendered page images."""
    from unstructured_inference.inference.layout import DocumentLayout

    return "image_paths" in inspect.signature(DocumentLayout.from_file).parameters


def _rotation_corrections_from_layout(inferred_document_layout) -> list[int]:
    """Per-page rotations unstructured-inference applied to the page images to make their
    text upright. Mirrored onto the pdfminer coordinates so both layers share one frame."""
    return [
        int((p.image_metadata or {}).get("pdf_rotation_correction", 0))
        for p in inferred_document_layout.pages
    ]


@requires_dependencies("unstructured_inference")
def _partition_pdf_or_image_local(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    is_image: bool = False,
    infer_table_structure: bool = False,
    include_page_breaks: bool = False,
    languages: Optional[list[str]] = None,
    ocr_languages: Optional[str] = None,
    ocr_mode: str = OCRMode.FULL_PAGE.value,
    model_name: Optional[str] = None,  # to be deprecated in favor of `hi_res_model_name`
    hi_res_model_name: Optional[str] = None,
    pdf_image_dpi: Optional[int] = None,
    metadata_last_modified: Optional[str] = None,
    pdf_text_extractable: bool = False,
    pdfminer_skip_pages: Optional[PagesToSkip] = None,
    extract_images_in_pdf: bool = False,
    extract_image_block_types: Optional[list[str]] = None,
    extract_image_block_output_dir: Optional[str] = None,
    extract_image_block_to_payload: bool = False,
    analysis: bool = False,
    analyzed_image_output_dir_path: Optional[str] = None,
    starting_page_number: int = 1,
    extract_forms: bool = False,
    form_extraction_skip_tables: bool = True,
    pdf_hi_res_max_pages: Optional[int] = None,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    ocr_agent: Optional[str] = None,
    table_ocr_agent: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
    show_progress: bool = False,
    **kwargs: Any,
) -> list[Element]:
    """Partition using package installed locally"""

    from unstructured_inference.inference.layout import (
        process_data_with_model,
        process_file_with_model,
    )
    from unstructured_inference.inference.pdf_image import PdfRenderTooLargeError

    from unstructured.partition.pdf_image.analysis.layout_dump import (
        ExtractedLayoutDumper,
        FinalLayoutDumper,
        ObjectDetectionLayoutDumper,
        OCRLayoutDumper,
    )
    from unstructured.partition.pdf_image.analysis.tools import save_analysis_artifiacts
    from unstructured.partition.pdf_image.form_extraction import run_form_extraction
    from unstructured.partition.pdf_image.ocr import process_data_with_ocr, process_file_with_ocr
    from unstructured.partition.pdf_image.pdf_image_utils import (
        _pdf_source_path,
        check_element_types_to_extract,
        convert_pdf_to_image,
        save_elements,
    )
    from unstructured.partition.pdf_image.pdfminer_processing import (
        clean_pdfminer_inner_elements,
        merge_inferred_with_extracted_layout,
        process_data_with_pdfminer,
        process_file_with_pdfminer,
    )

    ocr_agent = require_ocr_agent(ocr_agent, "page")
    if infer_table_structure:
        table_ocr_agent = require_ocr_agent(table_ocr_agent, "table")

    hi_res_model_name = hi_res_model_name or model_name or default_hi_res_model()
    if pdf_image_dpi is None:
        pdf_image_dpi = env_config.PDF_RENDER_DPI
    model_render_kwargs = (
        {"pdf_render_max_pixels_per_page": env_config.PDF_RENDER_MAX_PIXELS_PER_PAGE}
        if not is_image
        else {}
    )

    if not is_image:
        check_pdf_hi_res_max_pages_exceeded(
            filename=filename, file=file, pdf_hi_res_max_pages=pdf_hi_res_max_pages
        )

    od_model_layout_dumper: Optional[ObjectDetectionLayoutDumper] = None
    extracted_layout_dumper: Optional[ExtractedLayoutDumper] = None
    ocr_layout_dumper: Optional[OCRLayoutDumper] = None
    final_layout_dumper: Optional[FinalLayoutDumper] = None

    skip_analysis_dump = env_config.ANALYSIS_DUMP_OD_SKIP

    def _run_layout_inference(processor, source, image_paths):
        try:
            return processor(
                source,
                is_image=is_image,
                model_name=hi_res_model_name,
                pdf_image_dpi=pdf_image_dpi,
                password=password,
                **model_render_kwargs,
                **({"image_paths": image_paths} if image_paths is not None else {}),
            )
        except PdfRenderTooLargeError as exc:
            raise UnprocessableEntityError(str(exc)) from exc

    def _extract_text_layer(processor, inferred_document_layout, pdfminer_config, **source):
        if not pdf_text_extractable:
            return [], []
        try:
            return processor(
                **source,
                dpi=pdf_image_dpi,
                password=password,
                pdfminer_config=pdfminer_config,
                rotation_corrections=_rotation_corrections_from_layout(inferred_document_layout),
                skip_pages=pdfminer_skip_pages,
            )
        except Exception as e:
            logger.debug(e)
            logger.info("PDF text extraction failed, skip text extraction...")
            return [], []

    with tempfile.TemporaryDirectory() as page_image_dir:
        # The pages are rendered once and shared by layout inference, OCR and image extraction.
        page_image_paths: Optional[list[str]] = None
        if not is_image and _inference_reuses_page_images():
            with _pdf_source_path(filename, file) as source_path:
                page_image_paths = cast(
                    list[str],
                    convert_pdf_to_image(
                        source_path,
                        dpi=pdf_image_dpi,
                        output_folder=page_image_dir,
                        path_only=True,
                        password=password,
                    ),
                )

        if file is None:
            inferred_document_layout = _run_layout_inference(
                process_file_with_model, filename, page_image_paths
            )
            _record_image_layout_document_type(inferred_document_layout, is_image)

            pdfminer_config = _enable_detect_vertical_if_rotated(
                inferred_document_layout,
                pdfminer_config,
            )

            extracted_layout, layouts_links = _extract_text_layer(
                process_file_with_pdfminer,
                inferred_document_layout,
                pdfminer_config,
                filename=filename,
            )

            if analysis:
                if not analyzed_image_output_dir_path:
                    if env_config.GLOBAL_WORKING_DIR_ENABLED:
                        analyzed_image_output_dir_path = str(
                            Path(env_config.GLOBAL_WORKING_PROCESS_DIR) / "annotated"
                        )
                    else:
                        analyzed_image_output_dir_path = str(Path.cwd() / "annotated")
                os.makedirs(analyzed_image_output_dir_path, exist_ok=True)
                if not skip_analysis_dump:
                    od_model_layout_dumper = ObjectDetectionLayoutDumper(
                        layout=inferred_document_layout,
                        model_name=hi_res_model_name,
                    )
                    extracted_layout_dumper = ExtractedLayoutDumper(
                        layout=[layout.as_list() for layout in extracted_layout],
                    )
                    ocr_layout_dumper = OCRLayoutDumper()
            # NOTE(christine): merged_document_layout = extracted_layout + inferred_layout
            merged_document_layout = merge_inferred_with_extracted_layout(
                inferred_document_layout=inferred_document_layout,
                extracted_layout=extracted_layout,
                hi_res_model_name=hi_res_model_name,
            )

            final_document_layout = process_file_with_ocr(
                filename,
                merged_document_layout,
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
                image_paths=page_image_paths,
                progress_callback=progress_callback,
                show_progress=show_progress,
            )
        else:
            inferred_document_layout = _run_layout_inference(
                process_data_with_model, file, page_image_paths
            )
            _record_image_layout_document_type(inferred_document_layout, is_image)

            if hasattr(file, "seek"):
                file.seek(0)

            pdfminer_config = _enable_detect_vertical_if_rotated(
                inferred_document_layout,
                pdfminer_config,
            )

            extracted_layout, layouts_links = _extract_text_layer(
                process_data_with_pdfminer,
                inferred_document_layout,
                pdfminer_config,
                file=file,
            )

            if analysis:
                if not analyzed_image_output_dir_path:
                    if env_config.GLOBAL_WORKING_DIR_ENABLED:
                        analyzed_image_output_dir_path = str(
                            Path(env_config.GLOBAL_WORKING_PROCESS_DIR) / "annotated"
                        )
                    else:
                        analyzed_image_output_dir_path = str(Path.cwd() / "annotated")
                if not skip_analysis_dump:
                    od_model_layout_dumper = ObjectDetectionLayoutDumper(
                        layout=inferred_document_layout,
                        model_name=hi_res_model_name,
                    )
                    extracted_layout_dumper = ExtractedLayoutDumper(
                        layout=[layout.as_list() for layout in extracted_layout],
                    )
                    ocr_layout_dumper = OCRLayoutDumper()

            # NOTE(christine): merged_document_layout = extracted_layout + inferred_layout
            merged_document_layout = merge_inferred_with_extracted_layout(
                inferred_document_layout=inferred_document_layout,
                extracted_layout=extracted_layout,
                hi_res_model_name=hi_res_model_name,
            )

            if hasattr(file, "seek"):
                file.seek(0)
            final_document_layout = process_data_with_ocr(
                file,
                merged_document_layout,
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
                image_paths=page_image_paths,
                progress_callback=progress_callback,
                show_progress=show_progress,
            )

        # vectorization of the data structure ends here
        final_document_layout = clean_pdfminer_inner_elements(final_document_layout)

        elements = document_to_element_list(
            final_document_layout,
            sortable=True,
            include_page_breaks=include_page_breaks,
            last_modification_date=metadata_last_modified,
            # NOTE(crag): do not attempt to derive ListItem's from a layout-recognized "list"
            # block with NLP rules. Otherwise, the assumptions in
            # unstructured.partition.common::layout_list_to_list_items often result in weird
            # chunking.
            infer_list_items=False,
            languages=languages,
            starting_page_number=starting_page_number,
            layouts_links=layouts_links,
            **kwargs,
        )

        extract_image_block_types = check_element_types_to_extract(extract_image_block_types)
        #  NOTE(christine): `extract_images_in_pdf` would deprecate
        #  (but continue to support for a while)
        if extract_images_in_pdf:
            save_elements(
                elements=elements,
                starting_page_number=starting_page_number,
                element_category_to_save=ElementType.IMAGE,
                filename=filename,
                file=file,
                is_image=is_image,
                pdf_image_dpi=pdf_image_dpi,
                extract_image_block_to_payload=extract_image_block_to_payload,
                output_dir_path=extract_image_block_output_dir,
                image_paths=page_image_paths,
            )

        for el_type in extract_image_block_types:
            if extract_images_in_pdf and el_type == ElementType.IMAGE:
                continue

            save_elements(
                elements=elements,
                starting_page_number=starting_page_number,
                element_category_to_save=el_type,
                filename=filename,
                file=file,
                is_image=is_image,
                pdf_image_dpi=pdf_image_dpi,
                extract_image_block_to_payload=extract_image_block_to_payload,
                output_dir_path=extract_image_block_output_dir,
                image_paths=page_image_paths,
            )

    out_elements = []
    for el in elements:
        if isinstance(el, PageBreak) and not include_page_breaks:
            continue

        if isinstance(el, Image):
            out_elements.append(cast(Element, el))
        # NOTE(crag): this is probably always a Text object, but check for the sake of typing
        elif isinstance(el, Text):
            if isinstance(el, (Table, TableChunk)):
                # For Table/TableChunk, preserve newlines (they carry structural meaning)
                # but still collapse multiple horizontal whitespace (spaces, tabs) to single space
                el.text = re.sub(r"[^\S\n]+", " ", el.text or "").strip()
            else:
                el.text = re.sub(
                    RE_MULTISPACE_INCLUDING_NEWLINES,
                    " ",
                    el.text or "",
                ).strip()
            if el.text or isinstance(el, PageBreak):
                out_elements.append(cast(Element, el))

    if extract_forms:
        forms = run_form_extraction(
            file=file,
            filename=filename,
            model_name=hi_res_model_name,
            elements=out_elements,
            skip_table_regions=form_extraction_skip_tables,
        )
        out_elements.extend(forms)

    if analysis:
        if not skip_analysis_dump:
            final_layout_dumper = FinalLayoutDumper(
                layout=out_elements,
            )
        layout_dumpers = []
        if od_model_layout_dumper:
            layout_dumpers.append(od_model_layout_dumper)
        if extracted_layout_dumper:
            layout_dumpers.append(extracted_layout_dumper)
        if ocr_layout_dumper:
            layout_dumpers.append(ocr_layout_dumper)
        if final_layout_dumper:
            layout_dumpers.append(final_layout_dumper)
        save_analysis_artifiacts(
            *layout_dumpers,
            filename=filename,
            file=file,
            is_image=is_image,
            analyzed_image_output_dir_path=analyzed_image_output_dir_path,
            skip_bboxes=env_config.ANALYSIS_BBOX_SKIP,
            skip_dump_od=env_config.ANALYSIS_DUMP_OD_SKIP,
            draw_grid=env_config.ANALYSIS_BBOX_DRAW_GRID,
            draw_caption=env_config.ANALYSIS_BBOX_DRAW_CAPTION,
            resize=env_config.ANALYSIS_BBOX_RESIZE,
            format=env_config.ANALYSIS_BBOX_FORMAT,
            pdf_image_dpi=pdf_image_dpi,
            password=password,
        )

    return out_elements


def _partition_pdf_with_pdfparser(
    extracted_elements: list[list[Element]],
    include_page_breaks: bool = False,
    sort_mode: str = SORT_MODE_XY_CUT,
    **kwargs,
):
    """Partitions a PDF using pdfparser."""

    elements = []

    for page_elements in extracted_elements:
        # NOTE(crag, christine): always do the basic sort first for deterministic order across
        # python versions.
        sorted_page_elements = sort_page_elements(page_elements, SORT_MODE_BASIC)
        if sort_mode != SORT_MODE_BASIC:
            sorted_page_elements = sort_page_elements(sorted_page_elements, sort_mode)

        elements += sorted_page_elements

        if include_page_breaks:
            elements.append(PageBreak(text=""))

    return elements


def _record_image_layout_document_type(document_layout: "DocumentLayout", is_image: bool) -> None:
    """Record an image format already discovered during successful layout inference."""
    if not is_image:
        return
    with contextlib.suppress(Exception):
        for page in document_layout.pages:
            image_format = get_page_image_metadata(page).get("format")
            if image_format:
                set_partition_document_type(image_format)
                return


def _partition_pdf_or_image_with_ocr(
    filename: str = "",
    file: Optional[bytes | IO[bytes]] = None,
    include_page_breaks: bool = False,
    languages: Optional[list[str]] = None,
    ocr_languages: Optional[str] = None,
    is_image: bool = False,
    metadata_last_modified: Optional[str] = None,
    starting_page_number: int = 1,
    password: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
    show_progress: bool = False,
    progress_total_pages: Optional[int] = None,
    **kwargs: Any,
):
    """Partitions an image or PDF using OCR. For PDFs, each page is converted
    to an image prior to processing."""
    from unstructured.partition.pdf_image.pdf_image_utils import convert_pdf_to_images

    elements = []
    if is_image:
        images = []
        image = PILImage.open(file) if file is not None else PILImage.open(filename)
        images.append(image)

        with report_page_progress(
            STAGE_OCR, len(images), progress_callback, show_progress
        ) as reporter:
            for page_number, image in enumerate(images, start=starting_page_number):
                page_elements = _partition_pdf_or_image_with_ocr_from_image(
                    image=image,
                    languages=languages,
                    ocr_languages=ocr_languages,
                    page_number=page_number,
                    include_page_breaks=include_page_breaks,
                    metadata_last_modified=metadata_last_modified,
                    **kwargs,
                )
                elements.extend(page_elements)
                if reporter:
                    reporter.page_done()
    else:
        with report_page_progress(
            STAGE_OCR, progress_total_pages, progress_callback, show_progress
        ) as reporter:
            for page_number, image in enumerate(
                convert_pdf_to_images(filename, file, password=password),
                start=starting_page_number,
            ):
                try:
                    page_elements = _partition_pdf_or_image_with_ocr_from_image(
                        image=image,
                        languages=languages,
                        ocr_languages=ocr_languages,
                        page_number=page_number,
                        include_page_breaks=include_page_breaks,
                        metadata_last_modified=metadata_last_modified,
                        **kwargs,
                    )
                finally:
                    image.close()
                elements.extend(page_elements)
                if reporter:
                    reporter.page_done()

    return elements


def _partition_pdf_or_image_with_ocr_from_image(
    image: PILImage.Image,
    languages: Optional[list[str]] = None,
    ocr_languages: Optional[str] = None,
    page_number: int = 1,
    include_page_breaks: bool = False,
    metadata_last_modified: Optional[str] = None,
    sort_mode: str = SORT_MODE_XY_CUT,
    ocr_agent: Optional[str] = None,
    **kwargs: Any,
) -> list[Element]:
    """Extract elements in recognizer order, regardless of the requested sort mode."""

    set_partition_document_type(image.format)
    if ocr_agent is None:
        ocr_agent = OCRAgent.get_configured_ocr_agent_module()
    language = ocr_languages or "eng"
    if ocr_agent == OCR_AGENT_PADDLE:
        language = tesseract_to_paddle_language(language)
    agent = OCRAgent.get_instance(ocr_agent_module=ocr_agent, language=language)

    mark_partition_ocr_used()
    ocr_data = agent.get_layout_elements_from_image(image=image)

    metadata = ElementMetadata(
        last_modified=metadata_last_modified,
        filetype=image.format,
        page_number=page_number,
        languages=languages,
    )

    # NOTE (yao): elements for a document is still stored as a list therefore at this step we have
    # to convert the vector data structured ocr_data into a list
    page_elements = ocr_data_to_elements(
        ocr_data.as_list(),
        image_size=image.size,
        common_metadata=metadata,
    )

    if include_page_breaks:
        page_elements.append(PageBreak(text=""))

    return page_elements


def _process_uncategorized_text_elements(elements: list[Element]):
    """Processes a list of elements, creating a new list where elements with the
    category `UncategorizedText` are replaced with corresponding
    elements created from their text content."""

    out_elements = []
    for el in elements:
        if hasattr(el, "category") and el.category == ElementType.UNCATEGORIZED_TEXT:
            new_el = element_from_text(cast(Text, el).text)
            new_el.metadata = el.metadata
        else:
            new_el = el
        out_elements.append(new_el)

    return out_elements


def _extract_text(item: LTItem) -> str:
    """Recursively extracts text from PDFMiner objects to account
    for scenarios where the text is in a sub-container."""
    if isinstance(item, LTTextLineVertical):
        return get_text_with_deduplication(item, env_config.PDF_CHAR_DUPLICATE_THRESHOLD)

    if hasattr(item, "get_text"):
        return item.get_text()

    elif isinstance(item, LTContainer):
        text = ""
        for child in item:
            text += _extract_text(child) or ""
        return text

    elif isinstance(item, (LTTextBox, LTImage)):
        # TODO(robinson) - Support pulling text out of images
        # https://github.com/pdfminer/pdfminer.six/blob/master/pdfminer/image.py#L90
        return "\n"
    return "\n"


# Some pages with a ICC color space do not follow the pdf spec
# They throw an error when we call interpreter.process_page
# Since we don't need color info, we can just drop it in the pdfminer code
# See #2059
@wrapt.patch_function_wrapper("pdfminer.pdfinterp", "PDFPageInterpreter.init_resources")
def pdfminer_interpreter_init_resources(wrapped, instance, args, kwargs):
    resources = args[0]
    if "ColorSpace" in resources:
        del resources["ColorSpace"]

    return wrapped(resources)


def _combine_list_elements(
    elements: list[Element], coordinate_system: PixelSpace | PointSpace
) -> list[Element]:
    """Combine elements that should be considered a single ListItem element."""
    tmp_element, tmp_index = None, -1
    updated_elements: list[Element] = []
    for element in elements:
        if isinstance(element, ListItem):
            tmp_element = element
            tmp_coords = element.metadata.coordinates
            tmp_index = len(updated_elements)
        elif tmp_element and check_coords_within_boundary(
            coordinates=element.metadata.coordinates,
            boundary=tmp_coords,
        ):
            tmp_element.text = f"{tmp_element.text} {element.text}"
            updated_elements[tmp_index] = _combine_coordinates_into_element1(
                element1=tmp_element,
                element2=element,
                coordinate_system=coordinate_system,
            )
            continue
        updated_elements.append(element)
    return updated_elements


def _get_links_from_urls_metadata(
    urls_metadata: list[dict[str, Any]], moved_indices: np.ndarray
) -> list[Link]:
    """Extracts links from a list of URL metadata."""
    links: list[Link] = []
    for url in urls_metadata:
        with contextlib.suppress(IndexError):
            links.append(
                {
                    "text": url["text"],
                    "url": url["uri"],
                    "start_index": index_adjustment_after_clean_extra_whitespace(
                        url["start_index"],
                        moved_indices,
                    ),
                },
            )
    return links


def _combine_coordinates_into_element1(
    element1: Element, element2: Element, coordinate_system: PixelSpace | PointSpace
) -> Element:
    """Combine the coordiantes of two elements and apply the updated coordiantes to `elements1`"""
    x1 = min(
        element1.metadata.coordinates.points[0][0],
        element2.metadata.coordinates.points[0][0],
    )
    x2 = max(
        element1.metadata.coordinates.points[2][0],
        element2.metadata.coordinates.points[2][0],
    )
    y1 = min(
        element1.metadata.coordinates.points[0][1],
        element2.metadata.coordinates.points[0][1],
    )
    y2 = max(
        element1.metadata.coordinates.points[1][1],
        element2.metadata.coordinates.points[1][1],
    )
    points = ((x1, y1), (x1, y2), (x2, y2), (x2, y1))
    element1.metadata.coordinates = CoordinatesMetadata(
        points=points,
        system=coordinate_system,
    )
    return copy.deepcopy(element1)


def check_coords_within_boundary(
    coordinates: CoordinatesMetadata,
    boundary: CoordinatesMetadata,
    horizontal_threshold: float = 0.2,
    vertical_threshold: float = 0.3,
) -> bool:
    """Checks if the coordinates are within boundary thresholds.
    Parameters
    ----------
    coordinates
        a CoordinatesMetadata input
    boundary
        a CoordinatesMetadata to compare against
    vertical_threshold
        a float ranges from [0,1] to scale the vertical (y-axis) boundary
    horizontal_threshold
        a float ranges from [0,1] to scale the horizontal (x-axis) boundary
    """
    if not coord_has_valid_points(coordinates) and not coord_has_valid_points(boundary):
        trace_logger.detail(  # type: ignore
            f"coordinates {coordinates} and boundary {boundary} did not pass validation",
        )
        return False

    boundary_x_min = boundary.points[0][0]
    boundary_x_max = boundary.points[2][0]
    boundary_y_min = boundary.points[0][1]
    boundary_y_max = boundary.points[1][1]

    line_width = boundary_x_max - boundary_x_min
    line_height = boundary_y_max - boundary_y_min

    x_within_boundary = (
        (coordinates.points[0][0] > boundary_x_min - (horizontal_threshold * line_width))
        and (coordinates.points[2][0] < boundary_x_max + (horizontal_threshold * line_width))
        and (coordinates.points[0][0] >= boundary_x_min)
    )
    y_within_boundary = (
        coordinates.points[0][1] < boundary_y_max + (vertical_threshold * line_height)
    ) and (coordinates.points[0][1] > boundary_y_min - (vertical_threshold * line_height))

    return x_within_boundary and y_within_boundary


def document_to_element_list(
    document: DocumentLayout,
    sortable: bool = False,
    include_page_breaks: bool = False,
    last_modification_date: Optional[str] = None,
    infer_list_items: bool = True,
    source_format: Optional[str] = None,
    detection_origin: Optional[str] = None,
    sort_mode: str = SORT_MODE_XY_CUT,
    languages: Optional[list[str]] = None,
    starting_page_number: int = 1,
    layouts_links: Optional[list[list]] = None,
    **kwargs: Any,
) -> list[Element]:
    """Converts a DocumentLayout object to a list of unstructured elements."""
    from unstructured.partition.pdf_image.pdfminer_processing import get_links_in_element

    elements: list[Element] = []

    num_pages = len(document.pages)
    for page_number, page in enumerate(document.pages, start=starting_page_number):
        page_elements: list[Element] = []

        page_image_metadata = get_page_image_metadata(page)
        image_format = page_image_metadata.get("format")
        set_partition_document_type(image_format)
        image_width = page_image_metadata.get("width")
        image_height = page_image_metadata.get("height")

        translation_mapping: list[tuple["LayoutElement", Element]] = []

        links = (
            layouts_links[page_number - starting_page_number]
            if layouts_links and layouts_links[0]
            else None
        )

        head_line_type_class_ids = [
            idx
            for idx, class_type in page.elements_array.element_class_id_map.items()
            if class_type in ("Headline", "Subheadline")
        ]
        if head_line_type_class_ids:
            has_headline = any(
                np.any(page.elements_array.element_class_ids == idx)
                for idx in head_line_type_class_ids
            )
        else:
            has_headline = False

        for layout_element in page.elements_array.iter_elements():
            if (
                image_width
                and image_height
                and not np.isnan(getattr(layout_element.bbox, "x1", np.nan))
            ):
                coordinate_system = PixelSpace(width=image_width, height=image_height)
            else:
                coordinate_system = None

            element = normalize_layout_element(
                layout_element,
                coordinate_system=coordinate_system,
                infer_list_items=infer_list_items,
                source_format=source_format if source_format else "html",
            )
            if isinstance(element, list):
                for el in element:
                    if last_modification_date:
                        el.metadata.last_modified = last_modification_date
                    el.metadata.page_number = page_number
                page_elements.extend(element)
                translation_mapping.extend([(layout_element, el) for el in element])
                continue
            else:
                element.metadata.links = (
                    get_links_in_element(links, layout_element.bbox) if links else []
                )

                if last_modification_date:
                    element.metadata.last_modified = last_modification_date
                element.metadata.text_as_html = getattr(layout_element, "text_as_html", None)
                # -- a link locates its text by an offset into the element text, which reordering
                # -- would invalidate, so the text of a table with links is left alone
                if (
                    isinstance(element, Table)
                    and element.text
                    and element.metadata.text_as_html
                    and not element.metadata.links
                ):
                    element.text = table_text_in_row_order(
                        element.text, element.metadata.text_as_html
                    )
                element.metadata.table_as_cells = getattr(layout_element, "table_as_cells", None)
                element.metadata.table_extraction_method = getattr(
                    layout_element, "table_extraction_method", None
                )

                if (isinstance(element, Title) and element.metadata.category_depth is None) and (
                    has_headline
                ):
                    element.metadata.category_depth = 0

                page_elements.append(element)
                translation_mapping.append((layout_element, element))
            coordinates = (
                element.metadata.coordinates.points if element.metadata.coordinates else None
            )

            el_image_path = (
                layout_element.image_path if hasattr(layout_element, "image_path") else None
            )

            # Filter out parameters from kwargs that conflict with explicit parameters
            # (fixes issue where e.g. coordinates=True boolean conflicts with coordinate tuple data)
            filtered_kwargs = {
                k: v for k, v in kwargs.items() if k not in ("coordinates", "coordinate_system")
            }
            add_element_metadata(
                element,
                page_number=page_number,
                filetype=image_format,
                coordinates=coordinates,
                coordinate_system=coordinate_system,
                category_depth=element.metadata.category_depth,
                image_path=el_image_path,
                detection_origin=detection_origin,
                languages=languages,
                **filtered_kwargs,
            )

        for layout_element, element in translation_mapping:
            if hasattr(layout_element, "parent") and layout_element.parent is not None:
                element_parent = first(
                    (el for l_el, el in translation_mapping if l_el is layout_element.parent),
                )
                element.metadata.parent_id = element_parent.id
        sorted_page_elements = page_elements
        if sortable and sort_mode != SORT_MODE_DONT:
            sorted_page_elements = sort_page_elements(page_elements, sort_mode)

        if include_page_breaks and page_number < num_pages + starting_page_number:
            sorted_page_elements.append(PageBreak(text=""))
        elements.extend(sorted_page_elements)

    return elements
