# pyright: reportPrivateUsage=false

from __future__ import annotations

import copy
import itertools
import logging
import os
import re
import threading
import zipfile
from functools import cached_property
from typing import IO, Any, Callable, Iterable, Iterator, Mapping, Protocol, Type

import docx
from docx.document import Document
from docx.enum.section import WD_SECTION_START
from docx.exceptions import InvalidXmlError
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.parts.coreprops import CorePropertiesPart
from docx.oxml import OxmlElement
from docx.oxml import parser as docx_oxml_parser
from docx.oxml.ns import nsmap, qn
from docx.oxml.table import CT_Row, CT_Tbl, CT_Tc
from docx.oxml.text.hyperlink import CT_Hyperlink
from docx.oxml.text.paragraph import CT_P
from docx.oxml.xmlchemy import BaseOxmlElement
from docx.parts.document import DocumentPart
from docx.parts.hdrftr import FooterPart, HeaderPart
from docx.section import Section, _Footer, _Header
from docx.table import Table as DocxTable
from docx.table import _Cell, _Row
from docx.text.hyperlink import Hyperlink
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from lxml import etree
from typing_extensions import TypeAlias

from unstructured.chunking import add_chunking_strategy
from unstructured.cleaners.core import clean_bullets
from unstructured.common.html_table import (
    collapse_matrix_of_keyed_cells_to_spans,
    htmlify_matrix_of_spanned_cell_texts,
)
from unstructured.documents.elements import (
    Address,
    Element,
    ElementMetadata,
    EmailAddress,
    Footer,
    Header,
    Image,
    Link,
    ListItem,
    NarrativeText,
    PageBreak,
    Table,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import rewind_if_spooled
from unstructured.partition.common.lang import detect_languages
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.text_type import (
    is_bulleted_text,
    is_email_address,
    is_possible_narrative_text,
    is_us_city_state_zip,
)
from unstructured.partition.utils.config import env_config
from unstructured.partition.utils.constants import PartitionStrategy
from unstructured.telemetry import partition_runtime_telemetry
from unstructured.utils import is_temp_file_path

_EMPTY_ELEMENTS = (
    "r hyperlink sdt sdtContent smartTag ins del t delText bookmarkStart bookmarkEnd proofErr"
    " permStart permEnd commentRangeStart commentRangeEnd lastRenderedPageBreak"
)
_CONTENT_XPATH = (
    ".//w:t[string-length(.) > 0] | .//*[not(ancestor-or-self::w:pPr | ancestor-or-self::w:rPr"
    f" | ancestor-or-self::w:sdtPr) and not(contains(' {_EMPTY_ELEMENTS} ', concat(' ',"
    " local-name(), ' ')))]"
)

STYLE_TO_ELEMENT_MAPPING = {
    "Caption": Text,  # TODO(robinson) - add caption element type
    "Heading 1": Title,
    "Heading 2": Title,
    "Heading 3": Title,
    "Heading 4": Title,
    "Heading 5": Title,
    "Heading 6": Title,
    "Heading 7": Title,
    "Heading 8": Title,
    "Heading 9": Title,
    "Intense Quote": Text,  # TODO(robinson) - add quote element type
    "List": ListItem,
    "List 2": ListItem,
    "List 3": ListItem,
    "List Bullet": ListItem,
    "List Bullet 2": ListItem,
    "List Bullet 3": ListItem,
    "List Continue": ListItem,
    "List Continue 2": ListItem,
    "List Continue 3": ListItem,
    "List Number": ListItem,
    "List Number 2": ListItem,
    "List Number 3": ListItem,
    "List Paragraph": ListItem,
    "Macro Text": Text,
    "No Spacing": Text,
    "Quote": Text,  # TODO(robinson) - add quote element type
    "Subtitle": Title,
    "TOCHeading": Title,
    "Title": Title,
}

DETECTION_ORIGIN: str = "docx"
# -- CT_* stands for "complex-type", an XML element type in docx parlance --
BlockElement: TypeAlias = "CT_P | CT_Tbl"
BlockItem: TypeAlias = "Paragraph | DocxTable"


def register_picture_partitioner(picture_partitioner: PicturePartitionerT) -> None:
    """Specify a pluggable sub-partitioner to be used for partitioning DOCX images."""
    DocxPartitionerOptions.register_picture_partitioner(picture_partitioner)


# ================================================================================================
# DOCX DOMAIN MODEL DEFINITIONS
# ================================================================================================


class PicturePartitionerT(Protocol):
    """Defines the interface for a pluggable sub-partitioner for DOCX Picture objects.

    In Microsoft Word parlance, an image is a "picture". We use that term here for an image in a
    DOCX file both for domain consistency and because it conveniently avoids confusion with an
    `unstructured` `Image` element.

    A picture can be either *inline* or *floating*. An inline picture is treated like a big
    character in the text of a paragraph, moving with the text. A floating picture can be moved
    freely and text flows around it.

    Both inline and floating pictures are defined inside a paragraph in the DOCX file. A paragraph
    can have zero or more pictures. A DOCX picture partitioner takes a `docx` `Paragraph` object
    and generates an `Image` element for each picture found in that paragraph.
    """

    @classmethod
    def iter_elements(cls, paragraph: Paragraph, opts: DocxPartitionerOptions) -> Iterator[Image]:
        """Generate an `Image` element for each picture in `paragraph`."""
        ...


# ================================================================================================
# PARTITIONER
# ================================================================================================


@partition_runtime_telemetry("docx")
@apply_metadata(FileType.DOCX)
@add_chunking_strategy
def partition_docx(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    include_page_breaks: bool = True,
    include_image_alt_text: bool = False,
    infer_table_structure: bool = True,
    starting_page_number: int = 1,
    strategy: str | None = None,
    languages: list[str] | None = None,
    language_fallback: Callable[[str], list[str] | None] | None = None,
    skip_strikethrough: bool = False,
    **kwargs: Any,
) -> list[Element]:
    """Partitions Microsoft Word Documents in .docx format into its document elements.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    include_page_breaks
        When True, add a `PageBreak` element to the element-stream when a page-break is detected in
        the document. Note that not all DOCX files include page-break information.
    include_image_alt_text
        Only direct picture drawings are supported, not grouped or canvas pictures.
        If True, the default picture partitioner emits authored image titles/descriptions as
        Image elements without OCR. Registered picture partitioners keep control of their output.
    infer_table_structure
        If True, any Table elements that are extracted will also have a metadata field
        named "text_as_html" where the table's text content is rendered into an html string.
        I.e., rows and cells are preserved.
        Whether True or False, the "text" field is always present in any Table element
        and is the text content of the table (no structure).
    metadata_filename
        The filename to use for the metadata. Relevant because partition_doc converts the document
        to .docx before partition. We want the original source filename in the metadata.
    metadata_last_modified
        Override the last modified date for the document. Otherwise, use its embedded core-property
        modification date, falling back to the source file's modification date when available.
    starting_page_number
        Assign this number to the first page of this document and increment the page number from
        there.
    languages
        The languages present in the document, for use in language-aware element classification
        and `metadata.languages`. Language is auto-detected when not provided.
    language_fallback
        Optional callable for short ASCII text (fewer than 5 words) when language is auto-detected.
        Receives the text; returns a list of ISO 639-3 codes or None. Applies to both element
        classification and `metadata.languages`.
    skip_strikethrough
        Omit text with explicit single/double strikethrough run formatting. Defaults to False.
        Style-inherited strikethrough is not resolved. Drawings and page breaks are preserved.

    Notes
    -----
    For trusted documents only, set the process-wide environment variable
    `UNSTRUCTURED_DOCX_HUGE_TREE=1` to relax lxml's parser resource limits when loading oversized
    XML nodes in document XML parts (package metadata such as `[Content_Types].xml` and `.rels`
    uses `python-docx`'s separate `docx.opc.oxml` parser and is not affected). Because
    `partition_doc` and `partition_odt` convert inputs to `.docx` before partitioning, this
    setting covers them as well. While an opted-in load is running, other code in the same
    process that uses `python-docx` also receives the relaxed parser (with
    `resolve_entities=False` preserved).
    """
    opts = DocxPartitionerOptions.load(
        file=file,
        file_path=filename,
        converted=kwargs.get("metadata_file_type") in (FileType.DOC, FileType.ODT),
        skip_strikethrough=skip_strikethrough,
        include_page_breaks=include_page_breaks,
        include_image_alt_text=include_image_alt_text,
        infer_table_structure=infer_table_structure,
        starting_page_number=starting_page_number,
        strategy=strategy,
        languages=languages,
        language_fallback=language_fallback,
    )

    elements = _DocxPartitioner.iter_document_elements(opts)

    return list(elements)


_DOCX_PARSER_LOCK = threading.Lock()
_HUGE_TREE_ERROR_MARKERS = (
    "XML_PARSE_HUGE",
    "huge text node",
    "AttValue length too long",
)


def _is_huge_tree_error(exc: etree.XMLSyntaxError) -> bool:
    """Return True when `exc` reports an lxml/libxml2 parser resource limit."""
    resource_limit_code = getattr(etree.ErrorTypes, "ERR_RESOURCE_LIMIT", None)
    if resource_limit_code is not None and exc.code == resource_limit_code:
        return True
    message = str(exc)
    return any(marker in message for marker in _HUGE_TREE_ERROR_MARKERS)


def _load_docx_document(docx_file: str | IO[bytes]) -> Document:
    """Load a DOCX document, opting into lxml huge_tree only when explicitly enabled."""
    huge_tree = os.environ.get("UNSTRUCTURED_DOCX_HUGE_TREE", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if huge_tree:
        with _DOCX_PARSER_LOCK:
            original_parser = docx_oxml_parser.oxml_parser
            parser = etree.XMLParser(
                remove_blank_text=True,
                resolve_entities=False,
                huge_tree=True,
            )
            parser.set_element_class_lookup(docx_oxml_parser.element_class_lookup)
            docx_oxml_parser.oxml_parser = parser
            try:
                return docx.Document(docx_file)
            finally:
                docx_oxml_parser.oxml_parser = original_parser
    try:
        return docx.Document(docx_file)
    except etree.XMLSyntaxError as exc:
        if _is_huge_tree_error(exc):
            exc.add_note(
                "DOCX XML exceeded lxml's parser resource limit. "
                "For trusted inputs only, you can set UNSTRUCTURED_DOCX_HUGE_TREE=1."
            )
        raise


class DocxPartitionerOptions:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    _PicturePartitionerCls = None
    """Sub-partitioner used to extract pictures from a paragraph as `Image` elements.

    This value has module lifetime and is updated by calling the `register_picture_partitioner()`
    function defined in this module. The value sent to `register_picture_partitioner()` must be a
    pluggable sub-partitioner implementing the `PicturePartitionerT` interface. After
    registration, all paragraphs in subsequently partitioned DOCX documents will be sent to this
    sub-partitioner to extract images when so configured.
    """

    def __init__(
        self,
        *,
        file: IO[bytes] | None,
        file_path: str | None,
        include_page_breaks: bool,
        infer_table_structure: bool,
        converted: bool = False,
        starting_page_number: int = 1,
        strategy: str | None = None,
        languages: list[str] | None = None,
        language_fallback: Callable[[str], list[str] | None] | None = None,
        include_image_alt_text: bool = False,
        skip_strikethrough: bool = False,
    ):
        self._converted = converted
        self._file = file
        self._file_path = file_path
        self._skip_strikethrough = skip_strikethrough
        self._include_page_breaks = include_page_breaks
        self.include_image_alt_text = include_image_alt_text
        self._infer_table_structure = infer_table_structure
        self._strategy = strategy
        self._languages = languages
        self._language_fallback = language_fallback
        # -- options object maintains page-number state --
        self._page_counter = starting_page_number

    @classmethod
    def load(cls, **kwargs: Any) -> DocxPartitionerOptions:
        """Construct and validate an instance."""
        return cls(**kwargs)._validate()

    @classmethod
    def register_picture_partitioner(cls, picture_partitioner: PicturePartitionerT):
        """Specify a pluggable sub-partitioner to extract images from DOCX paragraphs."""
        cls._PicturePartitionerCls = picture_partitioner

    @cached_property
    def document(self) -> Document:
        """The python-docx `Document` object loaded from file or filename.

        Content python-docx would skip because a wrapper element encloses it is lifted into place
        first; see `_unwrap_nested_content()`. A link stored as a field becomes a regular hyperlink;
        see `_link_hyperlink_fields()`. A table row deleted with track changes on is removed; see
        `_remove_deleted_rows()`. An equation is replaced with its text; see
        `_render_equations()`. A page or column break between words becomes a line break; see
        `_render_breaks_between_words()`.
        """
        document = _load_docx_document(self._docx_file)
        for part in document.part.package.iter_parts():
            if isinstance(part, (DocumentPart, HeaderPart, FooterPart)):
                _link_hyperlink_fields(part)
                _unwrap_nested_content(part.element)
                _remove_deleted_rows(part.element)
                _render_legacy_form_fields(part.element)
                if self._skip_strikethrough:
                    _remove_struck_text(part.element)
                _unwrap_ruby_base(part.element)
                _render_equations(part.element)
                _render_breaks_between_words(part.element)
        return document

    @cached_property
    def include_page_breaks(self) -> bool:
        """When True, include `PageBreak` elements in element-stream.

        Note that regardless of this setting, page-breaks are detected, and page-number is tracked
        and included in element metadata. Only the presence of distinct `PageBreak` elements (which
        contain no text) in the element stream is affected.
        """
        return self._include_page_breaks

    def increment_page_number(self) -> Iterator[PageBreak]:
        """Increment page-number by 1 and generate a PageBreak element if enabled."""
        self._page_counter += 1
        # -- only emit page-breaks when enabled --
        if self._include_page_breaks:
            yield PageBreak("", detection_origin=DETECTION_ORIGIN)

    @cached_property
    def infer_table_structure(self) -> bool:
        """True when partitioner should compute and apply `text_as_html` metadata for tables."""
        return self._infer_table_structure

    @cached_property
    def languages(self) -> list[str]:
        """The (human) languages present in the document, for language-aware classification.

        User-specified `languages` when provided, otherwise detected from the document text.
        Falls back to ["eng"] when no languages are available.

        `[""]` only leaves `metadata.languages` empty. The language is still detected here because
        paragraphs in other languages would be classified by the rules for English otherwise.
        """
        detected_languages = detect_languages(
            text=self._document_text,
            languages=None if self._languages == [""] else self._languages,
            language_fallback=self._language_fallback,
        )
        return detected_languages if detected_languages is not None else ["eng"]

    @cached_property
    def last_modified(self) -> str | None:
        """The best last-modified date available, None if no sources are available."""
        # -- Access the existing part directly: Document.core_properties creates one with the
        # -- current time when it is absent, which is not the source document's modification date.
        if not self._converted:
            package = self.document.part.package
            for relationship in (
                RT.CORE_PROPERTIES,
                "http://schemas.openxmlformats.org/officedocument/2006/relationships/"
                "metadata/core-properties",
            ):
                try:
                    part = package.part_related_by(relationship)
                    if not isinstance(part, CorePropertiesPart):
                        continue
                    modified = part.core_properties.modified
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                    continue
                if modified is not None:
                    # Ignore the python-docx template date and sandboxed pandoc's epoch.
                    timestamp = modified.isoformat(timespec="seconds")
                    if timestamp not in ("2013-12-23T23:15:00+00:00", "1970-01-01T00:00:00+00:00"):
                        return timestamp

        if not self._file_path:
            return None

        return (
            None if is_temp_file_path(self._file_path) else get_last_modified_date(self._file_path)
        )

    @cached_property
    def metadata_file_path(self) -> str | None:
        """The best available file-path for this document or `None` if unavailable."""
        return self._file_path

    @property
    def metadata_page_number(self) -> int | None:
        """The current page number to report in metadata, or None if we can't really tell.

        Page numbers are not added to element metadata if we can't find any page-breaks in the
        document (which may be a common case).

        In the DOCX format, determining page numbers is strictly a best-efforts attempt since
        actual page-breaks are determined at rendering time (e.g. printing) based on the
        font-metrics of the target device. Explicit (hard) page-breaks are always recorded in the
        docx file but the rendered page-breaks are only added optionally.
        """
        return self._page_counter if self._document_contains_pagebreaks else None

    @property
    def page_number(self) -> int:
        """The current page number.

        Note this value may not represent the actual rendered page number when rendered page-break
        indicators are not present in the document (not uncommon). Use `.metadata_page_number` for
        metadata purposes, which is `None` when rendered page-breaks are not present in this
        document.
        """
        return self._page_counter

    @cached_property
    def picture_partitioner(self) -> PicturePartitionerT:
        """The sub-partitioner to use for DOCX image extraction."""
        # -- Note this value has partitioning-run scope. An instance of this options class is
        # -- instantiated once per partitioning run (each document can have different options).
        # -- Because this is a lazyproperty, it is computed only on the first reference. All
        # -- subsequent references during the same partitioning run will get the same value. This
        # -- ensures image extraction is processed consistently within a single document.
        return self._PicturePartitionerCls or _NullPicturePartitioner

    @cached_property
    def strategy(self) -> str:
        """The partitioning strategy for this document.

        One of "hi_res", "fast", and a few others. These are available as class attributes on
        `unstructured.partition.utils.constants.PartitionStrategy` but resolve to str values.
        """
        return PartitionStrategy.HI_RES if self._strategy is None else self._strategy

    @cached_property
    def _document_text(self) -> str:
        """The text of each body, table and text-box paragraph, used for language detection."""
        body = self.document.element.body
        box_table_anchors = _box_table_anchors(body)
        paragraphs = body.xpath(".//w:p[not(ancestor::w:txbxContent)]")
        texts = (
            _paragraph_text(Paragraph(text_p, None))  # pyright: ignore[reportArgumentType]
            for p in paragraphs
            for text_p in _iter_with_text_box_paragraphs(
                _prepared_box_table_paragraph(p) if p in box_table_anchors else p,
                include_box_tables=p in box_table_anchors,
            )
        )
        return " ".join(text for text in texts if text.strip())

    @cached_property
    def _document_contains_pagebreaks(self) -> bool:
        """True when there is at least one page-break detected in the document.

        Only `w:lastRenderedPageBreak` elements reliably indicate a page-break. These are reliably
        inserted by Microsoft Word, but probably don't appear in documents converted into .docx
        format from for example .odt format.
        """
        xpath = (
            # NOTE(scanny) - w:lastRenderedPageBreak (lrpb) is run (w:r) inner content. `w:r` can
            # appear in a paragraph (w:p). w:r can also appear in a hyperlink (w:hyperlink), which
            # is w:p inner-content and both of these can occur inside a table-cell as well as the
            # document body
            "./w:body/w:p/w:r/w:lastRenderedPageBreak"
            " | ./w:body/w:p/w:hyperlink/w:r/w:lastRenderedPageBreak"
            " | ./w:body/w:tbl//w:tc/w:p/w:r/w:lastRenderedPageBreak"
            " | ./w:body/w:tbl//w:tc/w:p/w:hyperlink/w:r/w:lastRenderedPageBreak"
        )

        return bool(self.document.element.xpath(xpath))

    @cached_property
    def _docx_file(self) -> str | IO[bytes]:
        """The Word 2007+ document file to be partitioned.

        This is either a `str` path or a file-like object. `python-docx` accepts either for opening
        a document file.
        """
        if self._file_path:
            return self._file_path

        assert self._file is not None  # -- assured by `._validate()` --
        return rewind_if_spooled(self._file)

    def _validate(self) -> DocxPartitionerOptions:
        """Raise on first invalide option, return self otherwise."""
        # -- provide distinguished error between "file-not-found" and "not-a-DOCX-file" --
        if self._file_path:
            if not os.path.isfile(self._file_path):
                raise FileNotFoundError(f"no such file or directory: {repr(self._file_path)}")
            if not zipfile.is_zipfile(self._file_path):
                raise ValueError(f"not a ZIP archive (so not a DOCX file): {repr(self._file_path)}")
        elif self._file:
            if not zipfile.is_zipfile(self._file):
                raise ValueError(f"not a ZIP archive (so not a DOCX file): {repr(self._file)}")
        else:
            raise ValueError(
                "no DOCX document specified, either `filename` or `file` argument must be provided"
            )

        return self


class _DocxPartitioner:
    """Provides `.partition()` for MS-Word 2007+ (.docx) files."""

    def __init__(self, opts: DocxPartitionerOptions) -> None:
        self._opts = opts
        # -- layout-grid cells left for `text_as_html` across all tables of this document --
        self._table_grid_cells_remaining = env_config.DOCX_TABLE_MAX_CELLS
        # -- paragraph-style name by style-id, see `._style_name()` --
        self._style_names: dict[str | None, str] = {}
        # -- True right after a table whose last row is split across pages, see
        # -- `_table_page_breaks()` --
        self._follows_split_row = False

    @classmethod
    def iter_document_elements(cls, opts: DocxPartitionerOptions) -> Iterator[Element]:
        """Partition MS Word documents (.docx format) into its document elements."""
        self = cls(opts)
        # NOTE(scanny): It's possible for a Word document to have no sections. In particular, a
        # Microsoft Teams chat transcript exported to DOCX contains no sections. Such a
        # "section-less" document has to be interated differently and has no headers or footers and
        # therefore no page-size or margins.
        return (
            self._iter_document_elements()
            if self._document_contains_sections
            else self._iter_sectionless_document_elements()
        )

    def _iter_document_elements(self) -> Iterator[Element]:
        """Generate each document-element in (docx) `document` in document order."""
        sections = iter(enumerate(self._document.sections))
        section_idx, section = next(sections)

        yield from self._iter_section_page_breaks(section_idx, section)
        yield from self._iter_section_headers(section)

        # -- Iterate document blocks only once. `Section.iter_inner_content()` scans from the start
        # -- of the document to find each section's boundaries, which becomes prohibitively
        # -- expensive for documents with many sections and paragraphs.
        for block_item in self._document.iter_inner_content():
            # -- a block-item can be a Paragraph or a Table, maybe others later so elif here.
            # -- Paragraph is more common so check that first.
            if isinstance(block_item, Paragraph):
                yield from self._iter_paragraph_elements(block_item)
            elif isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
                block_item, DocxTable
            ):
                yield from self._iter_table_element(block_item, self._list_labels)

            # -- A paragraph-level sectPr marks the final paragraph governed by the current
            # -- section. The final section's sectPr lives directly under w:body, so it is handled
            # -- after the loop.
            if (
                isinstance(block_item, Paragraph)
                and block_item._p.pPr is not None
                and block_item._p.pPr.sectPr is section._sectPr
            ):
                yield from self._iter_section_footers(section)
                next_section = next(sections, None)
                if next_section is None:
                    return
                section_idx, section = next_section
                yield from self._iter_section_page_breaks(section_idx, section)
                yield from self._iter_section_headers(section)

        yield from self._iter_section_footers(section)

    def _iter_sectionless_document_elements(self) -> Iterator[Element]:
        """Generate each document-element in a docx `document` that has no sections.

        A "section-less" DOCX must be iterated differently. Also it will have no headers or footers
        (because those live in a section).
        """
        for block_item in self._document.iter_inner_content():
            if isinstance(block_item, Paragraph):
                yield from self._iter_paragraph_elements(block_item)
            # -- can only be a Paragraph or Table so far but more types may come later --
            elif isinstance(block_item, DocxTable):  # pyright: ignore[reportUnnecessaryIsInstance]
                yield from self._iter_table_element(block_item, self._list_labels)

    def _classify_paragraph_to_element(
        self, paragraph: Paragraph, label: str = ""
    ) -> Iterator[Element]:
        """Generate zero-or-one document element for `paragraph`.

        In Word, an empty paragraph is commonly used for inter-paragraph spacing. An empty paragraph
        does not contribute to the document-element stream and will not cause an element to be
        emitted.

        `label` is the auto-numbering label of the numbered paragraph this is, or a fragment of, and
        is prefixed to the text of whatever element it becomes.
        """
        text = _paragraph_text(paragraph)

        # -- blank paragraphs are commonly used for spacing between paragraphs and do not
        # -- contribute to the document-element stream
        if not text.strip():
            return

        metadata = self._paragraph_metadata(paragraph)

        # -- a list-item gets some special treatment, mutating the text to remove a
        # -- bullet-character if present
        if self._is_list_item(paragraph):
            clean_text = clean_bullets(text).strip()
            if clean_text:
                # -- measured from the end because the text can repeat the removed bullet --
                start = len(text.rstrip()) - len(clean_text)
                self._clip_links(metadata, start, len(clean_text))
                yield ListItem(
                    text=self._prefix_label(label, clean_text, metadata),
                    metadata=metadata,
                    detection_origin=DETECTION_ORIGIN,
                )
            return

        text = self._prefix_label(label, text, metadata)

        # -- determine element-type from an explicit Word paragraph-style if possible --
        TextSubCls = self._style_based_element_type(paragraph)
        if TextSubCls is ListItem and self._is_numbered_heading_in_list_style(paragraph):
            TextSubCls = None
        if TextSubCls:
            yield TextSubCls(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)
            return

        # -- try to recognize the element type by parsing its text --
        TextSubCls = self._parse_paragraph_text_for_element_type(paragraph)
        if TextSubCls:
            yield TextSubCls(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)
            return

        # -- if all that fails we give it the default `Text` element-type --
        yield Text(text, metadata=metadata, detection_origin=DETECTION_ORIGIN)

    @staticmethod
    def _prefix_label(label: str, text: str, metadata: ElementMetadata) -> str:
        """`text` with `label` in front, and the link offsets in `metadata` moved to match."""
        if not label:
            return text
        if metadata.links:
            shift = len(label) + 1
            metadata.links = [
                {**link, "start_index": link["start_index"] + shift} for link in metadata.links
            ]
        return f"{label} {text}"

    @staticmethod
    def _clip_links(metadata: ElementMetadata, start: int, length: int) -> None:
        """Make the links in `metadata` match text reduced to `length` characters from `start`.

        A link that reaches outside the kept text loses those characters, and is removed when none
        of its text is left.
        """
        if not metadata.links:
            return
        links: list[Link] = []
        for link in metadata.links:
            link_text, link_start = link["text"] or "", link["start_index"] - start
            kept_text = link_text[max(0, -link_start) : max(0, length - link_start)]
            if kept_text:
                links.append(Link(text=kept_text, url=link["url"], start_index=max(0, link_start)))
        metadata.links = links or None
        metadata.link_texts = [link["text"] or "" for link in links] or None
        metadata.link_urls = [link["url"] for link in links] or None

    def _convert_table_to_html(
        self, table: DocxTable, labels: Mapping[CT_P, str] | None = None
    ) -> str | None:
        """HTML string version of `table`, or `None` when its layout-grid is too large.

        Example:

            <table>
            <tbody>
            <tr><th>item  </th><th style="text-align: right;">  qty</th></tr>
            <tr><td>spam  </td><td style="text-align: right;">   42</td></tr>
            <tr><td>eggs  </td><td style="text-align: right;">  451</td></tr>
            <tr><td>bacon </td><td style="text-align: right;">    0</td></tr>
            </tbody>
            </table>

        A merged cell (`gridSpan` and/or `vMerge`) is emitted as a single `<td>` carrying the
        appropriate `colspan`/`rowspan` attribute rather than being repeated into every grid
        position it visually covers.

        `is_nested` is used for recursive calls when a nested table is encountered. Certain
        behaviors are different in that case, but the caller can safely ignore that parameter and
        allow it to take its default value.

        The HTML needs a matrix with one entry per layout-grid position. Those counts come from
        `w:gridBefore`, `w:gridAfter` and `w:gridSpan` values, which a small document can set to
        millions, so `None` is returned once this document's tables exceed `DOCX_TABLE_MAX_CELLS`
        grid positions in total. The table's text is still extracted.

        `labels` has the auto-numbering label of each paragraph that shows one, see
        `_advance_table_numbering()`.
        """
        labels = labels or {}
        try:
            n_grid_cells = sum(_row_grid_width(row) for row in table.rows)
        except Exception as e:
            # -- e.g. a `w:gridSpan` value that is not a number; the grid size is unknown, so do
            # -- not expand it. The table's text is still extracted from its physical cells. --
            logging.warning(
                f"Omitting text_as_html for a DOCX table with invalid layout-grid values: {e}"
            )
            return None
        if n_grid_cells > self._table_grid_cells_remaining:
            logging.warning(
                f"Omitting text_as_html for a DOCX table spanning {n_grid_cells:,} layout-grid"
                f" cells: the document's tables exceed DOCX_TABLE_MAX_CELLS"
                f" ({env_config.DOCX_TABLE_MAX_CELLS:,})."
            )
            return None
        self._table_grid_cells_remaining -= n_grid_cells

        # -- a cell spanning several grid positions is repeated once per position; compute its
        # -- text once --
        cell_texts: dict[Any, str] = {}

        # -- The origin `tc` of the vertical span covering each grid column, tracked while rows
        # -- are visited top-down. This resolves `vMerge="continue"` without `row.cells`, which
        # -- recurses to the cell above once per merged row and raises RecursionError on a long
        # -- merge (the recursion is inside python-docx, so it can't be raised on its behalf). --
        vmerge_origins: dict[int, Any] = {}

        def iter_cell_block_items(cell: _Cell) -> Iterator[str]:
            """Generate the text of each paragraph or table in `cell` as a separate string.

            A table nested in `cell` is converted to the normalized text it contains.
            """
            for block_item in cell.iter_inner_content():
                if isinstance(paragraph := block_item, Paragraph):
                    # -- all docx content is ultimately in a paragraph; a nested table contributes
                    # -- structure only
                    yield from _iter_paragraph_texts(paragraph._p, labels.get(paragraph._p, ""))
                elif isinstance(table := block_item, DocxTable):
                    # -- only the text matters, so visit each `tc` once rather than each grid
                    # -- position; a vMerge="continue" `tc` repeats the cell above it --
                    for row in table.rows:
                        for tc in row._tr.tc_lst:
                            if tc.vMerge != "continue":
                                yield cell_text(_Cell(tc, table))

        def cell_text(cell: _Cell) -> str:
            """The normalized text of `cell`, including that of any table nested in it."""
            if (text := cell_texts.get(cell._tc)) is None:
                text = " ".join(iter_cell_block_items(cell))
                text = cell_texts[cell._tc] = " ".join(text.split())
            return text

        def iter_row_cells(row: _Row) -> Iterator[tuple[str, _Cell | None]]:
            """Generate (cell_text, cell) for each layout-grid position in `row`.

            `cell` is `None` for a grid-position with no `tc` element -- the (rare) case of a row
            that starts late or ends early, or one where `row.cells` raises because the table has
            merged or malformed cells; `cell_text` is the empty string in each such case.
            """
            # -- Each omitted cell at the start of the row (pretty rare) gets the empty string.
            # -- This preserves column alignment when one or more initial cells are omitted.
            for _ in range(row.grid_cols_before):
                yield "", None

            try:
                # -- Walk the row's own `tc` elements and expand their grid spans by hand rather
                # -- than via `row.cells`: a `vMerge="continue"` tc is resolved to the origin
                # -- tracked for its grid column (the same underlying `tc` python-docx would
                # -- find by recursing upward), so no recursion runs however long the merge is.
                # -- A malformed row can still raise (e.g. `ValueError` from a tc wider than the
                # -- grid accounts for); that still skips the rest of the row, as before.
                offset = row.grid_cols_before
                covered_cols: set[int] = set()
                for tc in row._tr.tc_lst:
                    span = max(tc.grid_span, 1)
                    covered_cols.update(range(offset, offset + span))
                    if tc.vMerge == "continue":
                        # -- resolve to the tracked origin, as python-docx would by recursing
                        # -- upward. A "continue" with no origin in the row above is malformed;
                        # -- emit an empty position rather than its own text, matching the
                        # -- plain-text and emphasis walkers, which skip every continue tc.
                        origin = vmerge_origins.get(offset)
                        if origin is None:
                            # -- This continuation is unresolved: its starting column has no
                            # -- origin in the row above. It emits blanks for every column it
                            # -- covers, so none of those columns may retain an origin from
                            # -- older rows -- otherwise a later orphan "continue" in one of
                            # -- them resolves to stale text several rows up. Drop them here
                            # -- (the end-of-row pruning only removes columns this row did
                            # -- NOT cover, which is the opposite set for a spanned cell). --
                            for col in range(offset, offset + span):
                                vmerge_origins.pop(col, None)
                            for _ in range(span):
                                yield "", None
                            offset += span
                            continue
                        # -- A resolved continuation emits `origin` across its whole span,
                        # -- so every column it covers now displays that origin. Track it
                        # -- for all of them, not just the starting column: a non-starting
                        # -- column would otherwise keep an origin from an older row and a
                        # -- later orphan continuation there would re-emit stale text. --
                    else:
                        origin = tc
                    for col in range(offset, offset + span):
                        vmerge_origins[col] = origin
                    origin_cell = _Cell(origin, table)
                    for _ in range(span):
                        yield cell_text(origin_cell), origin_cell
                    offset += span
            except Exception as e:
                logging.warning(f"Skipping cell in _convert_table_to_html due to: {e}")
                yield "", None
            # -- An origin is only valid for the row immediately below it: a merged cell
            # -- continues from the cell above in the same column. When a row omits a
            # -- leading/trailing column (gridBefore/gridAfter) or is malformed, that
            # -- column has no cell in this row, so a later orphan "continue" must not
            # -- resolve back to a stale origin several rows up. Drop origins for every
            # -- column this row did not cover. --
            for col in set(vmerge_origins) - covered_cols:
                del vmerge_origins[col]

            # -- Each omitted cell at the end of the row (also rare) gets the empty string. --
            for _ in range(row.grid_cols_after):
                yield "", None

        def iter_row_merge_keyed_texts(row: _Row) -> Iterator[tuple[str, object]]:
            """Generate (cell_text, merge_key) for each layout-grid position in `row`.

            `merge_key` is shared by every grid-position spanned by the same merged cell (DOCX
            resolves both `gridSpan` and `vMerge="continue"` to the same underlying `tc` element),
            and is otherwise unique, so it can be fed to `collapse_matrix_of_keyed_cells_to_spans()`
            to recover the original merge geometry.
            """
            for text, cell in iter_row_cells(row):
                yield text, (cell._tc if cell is not None else object())

        matrix = [list(iter_row_merge_keyed_texts(row)) for row in table.rows]
        spanned_matrix = collapse_matrix_of_keyed_cells_to_spans(matrix)
        return htmlify_matrix_of_spanned_cell_texts(spanned_matrix)

    @cached_property
    def _document(self) -> Document:
        """The python-docx `Document` object loaded from file or filename."""
        return self._opts.document

    @cached_property
    def _document_contains_sections(self) -> bool:
        """True when there is at least one section in the document.

        This is always true for a document produced by Word, but may not always be the case when the
        document results from conversion or export. In particular, a Microsoft Teams chat-transcript
        export will have no sections.
        """
        return bool(self._document.sections)

    def _header_footer_text(self, hdrftr: _Header | _Footer) -> str:
        """The text enclosed in `hdrftr` as a single string.

        Each paragraph is included along with the text of each table cell and of each text box. The
        text of a text box follows that of the paragraph it is anchored in. Empty text is omitted.
        Each paragraph text-item is separated by a newline ("\n") although note that a paragraph
        that contains a line-break will also include a newline representing that line-break, so
        newlines do not necessarily distinguish separate paragraphs.

        The entire text of a table is included as a single string with a space separating the text
        of each cell.

        A header with no text or only whitespace returns the empty string ("").
        """

        def iter_hdrftr_texts(hdrftr: _Header | _Footer) -> Iterator[str]:
            """Generate each text item in `hdrftr` stripped of leading and trailing whitespace.

            This includes paragraphs as well as table cell contents.
            """
            # -- A corrupt DOCX can reference a header/footer part by a relationship-id that does
            # -- not resolve to a part. python-docx raises `KeyError` resolving that missing part;
            # -- treat it like an absent header/footer and contribute no text, but warn so the
            # -- dropped header/footer is observable rather than silently lost. --
            try:
                block_items = list(hdrftr.iter_inner_content())
            except KeyError as err:
                logging.warning(
                    "Skipping a header/footer with an unresolved relationship id %s", err
                )
                return
            for block_item in block_items:
                if isinstance(block_item, Paragraph):
                    yield from (text.strip() for text in _iter_paragraph_texts(block_item._p))
                # -- can only be a Paragraph or Table so far but more types may come later --
                elif isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
                    block_item, DocxTable
                ):
                    yield " ".join(self._iter_table_texts(block_item))

        return "\n".join(text for text in iter_hdrftr_texts(hdrftr) if text)

    def _is_list_item(self, paragraph: Paragraph) -> bool:
        """True when `paragraph` can be identified as a list-item.

        A paragraph is a list-item when its text starts with a bullet or it is numbered, directly or
        by its style. A numbered heading is not one, and neither is a paragraph numbered only by its
        style when that style maps to another element type.
        """
        if is_bulleted_text(paragraph.text):
            return True

        if _has_numbering_outside_text_boxes(paragraph._p):
            return not self._is_numbered_heading(paragraph)

        if not self._list_labels.has_style_numbering(paragraph):
            return False

        style_type = self._style_based_element_type(paragraph)
        if style_type is not None and style_type is not ListItem:
            return False
        return not self._has_outline_level(paragraph)

    def _is_numbered_heading_in_list_style(self, paragraph: Paragraph) -> bool:
        """True when a numbered heading has a list-mapped style, which must not make it a list-item.

        Its type is then left to the text heuristics, like any other numbered heading.
        """
        own_num_ids = paragraph._p.xpath("./w:pPr/w:numPr/w:numId/@w:val")
        is_numbered = (
            own_num_ids[0] not in ("", "0")
            if own_num_ids
            else self._list_labels.has_style_numbering(paragraph)
        )
        return is_numbered and self._is_numbered_heading(paragraph)

    def _is_numbered_heading(self, paragraph: Paragraph) -> bool:
        """True when a numbered `paragraph` is a heading, by a title style or an outline level.

        A paragraph with no explicit style is in the default style, which is not a title style.
        """
        if not paragraph._p.xpath("./w:pPr/w:pStyle"):
            return self._has_outline_level(paragraph)
        return self._style_based_element_type(paragraph) is Title or self._has_outline_level(
            paragraph
        )

    def _has_outline_level(self, paragraph: Paragraph) -> bool:
        """True when `paragraph` or its style chain gives it a heading outline level, 0 to 8.

        The nearest `w:outlineLvl` decides; level 9 is body text.
        """
        own = paragraph._p.xpath("./w:pPr/w:outlineLvl/@w:val")
        if own:
            return self._is_heading_outline_level(own[0])
        style = self._list_labels.style_of(paragraph)
        if style is None:
            return False
        return self._style_has_outline_level(style)

    @cached_property
    def _style_outline_levels(self) -> dict[str, bool]:
        """Whether each style seen so far gives a heading outline level, by style-id."""
        return {}

    def _style_has_outline_level(self, style: Any) -> bool:
        """True when the nearest `w:outlineLvl` in the chain starting at `style` is 0 to 8.

        The answer is recorded for every style on the way to it, so a chain is walked only once.
        """
        levels = self._style_outline_levels
        walked: dict[str, None] = {}
        result = False
        while style is not None and style.style_id not in walked:
            if style.style_id in levels:
                result = levels[style.style_id]
                break
            walked[style.style_id] = None
            level = style.element.xpath("./w:pPr/w:outlineLvl/@w:val")
            if level:
                result = self._is_heading_outline_level(level[0])
                break
            style = getattr(style, "base_style", None)
        levels.update(dict.fromkeys(walked, result))
        return result

    @staticmethod
    def _is_heading_outline_level(value: str) -> bool:
        """True when `value` is a `w:outlineLvl` that marks a heading, an integer 0 to 8."""
        try:
            return 0 <= int(value) <= 8
        except ValueError:
            return False

    @cached_property
    def _list_labels(self) -> _ListLabels:
        """Auto-numbering label renderer, holding list counters for this partitioning run."""
        return _ListLabels(self._document)

    def _iter_paragraph_elements(self, paragraph: Paragraph) -> Iterator[Element]:
        """Generate zero-or-more document elements for `paragraph`.

        The generated elements can be both textual elements and PageBreak elements. An empty
        paragraph produces no elements of its own. The elements of the paragraphs in a text box
        anchored in `paragraph` follow those of the part of `paragraph` on the page of the run that
        anchors the text box, see `._iter_text_box_elements()`.
        """

        has_box_table = paragraph._p in self._box_table_anchors
        label = self._list_labels.label(paragraph)
        # -- a page-break at the start of the text after a split table row is not a new page --
        ignore_page_break = self._follows_split_row and _starts_with_page_break(paragraph._p)
        self._follows_split_row = False
        for page, (fragment, picture_fragment) in enumerate(_paragraph_pages(paragraph)):
            if page:
                if not ignore_page_break:
                    yield from self._opts.increment_page_number()
                ignore_page_break = False
            if fragment is None:
                continue
            if has_box_table:
                # The block reader can unwrap alternatives only in its own XML. A missing
                # picture fragment already gave us a private copy of this side of the break.
                if picture_fragment is not None:
                    fragment = Paragraph(copy.deepcopy(fragment._p), fragment._parent)
                _prepare_text_box_tables(fragment._p, paragraph._p.nsmap)
            if has_box_table or picture_fragment is not None:
                yield from self._classify_paragraph_to_element(fragment, label)
                if _paragraph_text(fragment).strip():
                    label = ""
            if picture_fragment is not None:
                yield from self._iter_paragraph_images(picture_fragment)
            yield from self._iter_text_box_elements(fragment, _text_boxes(fragment._p))

    @cached_property
    def _box_table_anchors(self) -> set[CT_P]:
        """Body paragraphs whose shapes contain tables, including tables in nested boxes."""
        return _box_table_anchors(self._document.element.body)

    def _iter_text_box_elements(
        self, paragraph: Paragraph, text_boxes: Iterable[etree._Element]
    ) -> Iterator[Element]:
        """Generate the paragraphs and tables in each text box anchored in `paragraph`.

        Read the blocks of each box in document order. An inline DrawingML box containing
        only paragraphs contributes its runs directly to the anchor instead.

        A text box sits on the page of the run it is anchored in, so a rendered page-break in it
        neither splits its paragraph nor starts a page. Its paragraphs are not sent to the picture
        sub-partitioner, which already receives the paragraph the text box is anchored in.

        Each table advances the list counters of its enclosing box.
        """
        for text_box in text_boxes:
            # NOTE(tanishqbaweja): Word numbers the list paragraphs of each text box on their own,
            # apart from those of the body and of any other text box. [MS-DOC] 2.4.6.4 counts, for
            # a numbered paragraph, only the list paragraphs in the same "valid selection", and
            # 2.2.3 keeps a valid selection within one document part and, in the text-box part,
            # within one text box. So each text box gets list counters of its own.
            list_labels = self._list_labels.with_new_counters()
            for block in text_box.iterchildren(qn("w:p"), qn("w:tbl")):
                if isinstance(block, CT_Tbl):
                    yield from self._iter_table_element(
                        DocxTable(block, paragraph._parent),
                        list_labels,
                        count_page_breaks=False,
                    )
                    continue
                text_box_paragraph = Paragraph(block, paragraph._parent)
                label = list_labels.label(text_box_paragraph)
                yield from self._classify_paragraph_to_element(text_box_paragraph, label)
                yield from self._iter_text_box_elements(
                    text_box_paragraph, _text_boxes(text_box_paragraph._p)
                )

    def _iter_paragraph_emphasis(self, paragraph: Paragraph) -> Iterator[dict[str, str]]:
        """Generate e.g. {"text": "MUST", "tag": "b"} for emphasis, including hyperlink runs.

        The text of an inline shape goes between the text before and after it in the run that holds
        it, see `_paragraph_text()`, so such a run is reported in parts.
        """
        p = paragraph._p
        items = _paragraph_text_items(p)
        contents = _iter_run_contents(p, items, *_RUN_TEXT_TAGS)
        for r, run_contents in itertools.groupby(contents, key=lambda e: e.getparent()):
            text = "".join(str(e) for e in run_contents).strip()
            if not text:
                continue
            run = Run(r, paragraph)
            for attribute, tag in (("bold", "b"), ("italic", "i")):
                try:
                    enabled = getattr(run, attribute)
                except InvalidXmlError:
                    # -- only a run directly in the paragraph --
                    if r.getparent() is p:
                        raise
                    continue
                if enabled:
                    yield {"text": text, "tag": tag}

    def _iter_paragraph_images(self, paragraph: Paragraph) -> Iterator[Image]:
        """Generate `Image` element for each picture shape in `paragraph` when so configured."""
        # -- Delegate this job to the pluggable Picture partitioner. Note the default picture
        # -- partitioner does not extract images.
        PicturePartitionerCls = self._opts.picture_partitioner
        yield from PicturePartitionerCls.iter_elements(paragraph, self._opts)

    def _iter_section_footers(self, section: Section) -> Iterator[Footer]:
        """Generate any `Footer` elements defined for this section.

        A Word document has up to three header and footer definition pairs for each document
        section, a primary, first-page, and even-page header and footer. The first-page pair
        applies only to the first page of the section (perhaps a title page or chapter start). The
        even-page pair is used in book-bound documents where there are both recto and verso pages
        (it is applied to verso (even-numbered) pages). A page where neither more specialized
        footer applies uses the primary footer.
        """

        def iter_footer(footer: _Footer, header_footer_type: str) -> Iterator[Footer]:
            """Generate zero-or-one Footer elements for `footer`."""
            if footer.is_linked_to_previous:
                return
            text = self._header_footer_text(footer)
            if not text:
                return
            yield Footer(
                text=text,
                detection_origin=DETECTION_ORIGIN,
                metadata=ElementMetadata(
                    filename=self._opts.metadata_file_path,
                    header_footer_type=header_footer_type,
                    category_depth=0,
                ),
            )

        yield from iter_footer(section.footer, "primary")
        if section.different_first_page_header_footer:
            yield from iter_footer(section.first_page_footer, "first_page")
        if self._document.settings.odd_and_even_pages_header_footer:
            yield from iter_footer(section.even_page_footer, "even_page")

    def _iter_section_headers(self, section: Section) -> Iterator[Header]:
        """Generate `Header` elements for this section if it has them.

        See `._iter_section_footers()` docstring for more on docx headers and footers.
        """

        def maybe_iter_header(header: _Header, header_footer_type: str) -> Iterator[Header]:
            """Generate zero-or-one Header elements for `header`."""
            if header.is_linked_to_previous:
                return
            text = self._header_footer_text(header)
            if not text:
                return
            yield Header(
                text=text,
                detection_origin=DETECTION_ORIGIN,
                metadata=ElementMetadata(
                    filename=self._opts.metadata_file_path,
                    header_footer_type=header_footer_type,
                    category_depth=0,  # -- headers are always at the root level}
                ),
            )

        yield from maybe_iter_header(section.header, "primary")
        if section.different_first_page_header_footer:
            yield from maybe_iter_header(section.first_page_header, "first_page")
        if self._document.settings.odd_and_even_pages_header_footer:
            yield from maybe_iter_header(section.even_page_header, "even_page")

    def _iter_section_page_breaks(self, section_idx: int, section: Section) -> Iterator[PageBreak]:
        """Generate zero-or-one `PageBreak` document elements for `section`.

        A docx section has a "start" type which can be "continuous" (no page-break), "nextPage",
        "evenPage", or "oddPage". For the next, even, and odd varieties, a `w:renderedPageBreak`
        element signals one page break. Here we only need to handle the case where we need to add
        another, for example to go from one odd page to another odd page and we need a total of
        two page-breaks.
        """

        def page_is_odd() -> bool:
            return self._opts.page_number % 2 == 1

        start_type = section.start_type

        # -- This method is called upon entering a new section, which happens before any paragraphs
        # -- in that section are partitioned. A rendered page-break due to a section-start occurs
        # -- in the first paragraph of the section and so occurs _later_ in the proces. Here we
        # -- predict when two page breaks will be needed and emit one of them. The second will be
        # -- emitted by the rendered page-break to follow.

        if start_type == WD_SECTION_START.EVEN_PAGE:  # noqa
            # -- on an even page we need two total, add one to supplement the rendered page break
            # -- to follow. There is no "first-document-page" special case because 1 is odd.
            if not page_is_odd():
                yield from self._opts.increment_page_number()

        elif start_type == WD_SECTION_START.ODD_PAGE:
            # -- the first page of the document is an implicit "new" odd-page, so no page-break --
            if section_idx == 0:
                return
            if page_is_odd():
                yield from self._opts.increment_page_number()

        # -- otherwise, start-type is one of "continuous", "new-column", or "next-page", none of
        # -- which need our help to get the page-breaks right.
        return

    def _iter_table_element(
        self,
        table: DocxTable,
        list_labels: _ListLabels,
        *,
        count_page_breaks: bool = True,
    ) -> Iterator[Table | PageBreak]:
        """Generate a Table element for `table`, and a PageBreak for each page it starts."""
        labels = self._advance_table_numbering(table, list_labels)
        # -- at present, we always generate exactly one Table element, but we might want
        # -- to skip, for example, an empty table.
        html_table = (
            self._convert_table_to_html(table, labels) if self._opts.infer_table_structure else None
        )
        text_table = " ".join(self._iter_table_texts(table, labels))
        emphasized_text_contents, emphasized_text_tags = self._table_emphasis(table)
        starts_new_page, page_break_count = False, 0
        if count_page_breaks:
            starts_new_page, page_break_count, self._follows_split_row = _table_page_breaks(
                table._tbl, self._follows_split_row
            )

        if starts_new_page:
            yield from self._opts.increment_page_number()

        yield Table(
            text_table,
            detection_origin=DETECTION_ORIGIN,
            metadata=ElementMetadata(
                text_as_html=html_table,
                filename=self._opts.metadata_file_path,
                page_number=self._opts.metadata_page_number,
                last_modified=self._opts.last_modified,
                emphasized_text_contents=emphasized_text_contents or None,
                emphasized_text_tags=emphasized_text_tags or None,
            ),
        )

        # -- a table has the number of the page it starts on, what follows it is on the last one --
        for _ in range(page_break_count):
            yield from self._opts.increment_page_number()

    def _advance_table_numbering(
        self, table: DocxTable, list_labels: _ListLabels
    ) -> dict[CT_P, str]:
        """Advance `list_labels` for each numbered paragraph in `table`, in document order.

        Word counts the numbered paragraphs of a table like any other. `list_labels` holds the
        counters of the body, or of the text box the table is in.

        Returns the label of each paragraph that shows one, including those of nested tables. An
        empty numbered paragraph gives no label when its cell has other text, like one in the body,
        which gives no element. In a cell without text, such as one that only numbers its row, the
        label is all there is to see.
        """
        labels: dict[CT_P, str] = {}

        def number_cells(table: DocxTable) -> bool:
            """Add the labels of `table` to `labels`. True when one of its cells has text.

            Text is what `_iter_table_texts()` generates. A nested table reports whether it has any,
            so no paragraph is read again for each cell around it.
            """
            table_has_text = False
            for row in table.rows:
                for tc in row._tr.tc_lst:
                    if tc.vMerge == "continue":
                        continue
                    cell_has_text = False
                    labels_of_empty: dict[CT_P, str] = {}
                    for block_item in _Cell(tc, table).iter_inner_content():
                        if not isinstance(block_item, Paragraph):
                            cell_has_text = number_cells(block_item) or cell_has_text
                            continue
                        p, label = block_item._p, list_labels.label(block_item)
                        if cell_has_text and not label:
                            continue
                        text, *text_box_texts = (t.strip() for t in _iter_paragraph_texts(p))
                        cell_has_text = cell_has_text or bool(text) or any(text_box_texts)
                        if label:
                            (labels if text else labels_of_empty)[p] = label
                    if not cell_has_text:
                        labels.update(labels_of_empty)
                    table_has_text = table_has_text or cell_has_text
            return table_has_text

        number_cells(table)
        return labels

    def _iter_table_emphasis(self, table: DocxTable) -> Iterator[dict[str, str]]:
        """Generate e.g. {"text": "word", "tag": "b"} for each emphasis in `table`.

        Each cell is visited once, like `._iter_table_texts()`, rather than once per layout-grid
        position it spans. Nested tables and text boxes are visited in document order, just like
        their text.
        A paragraph whose formatting cannot be read (e.g. a `w:b` value that is not a boolean)
        contributes no emphasis, and the rest of the table is unaffected.
        """
        for row in table.rows:
            for tc in row._tr.tc_lst:
                # -- vMerge="continue" indicates a spanned cell in a vertical merge --
                if tc.vMerge == "continue":
                    continue
                for block_item in _Cell(tc, table).iter_inner_content():
                    if isinstance(block_item, DocxTable):
                        yield from self._iter_table_emphasis(block_item)
                        continue
                    for p in _iter_with_text_box_paragraphs(block_item._p):
                        # -- collect the paragraph's emphasis before yielding any, so a failure part
                        # -- way through drops the whole paragraph and leaves no partial entries --
                        try:
                            emphases = list(
                                self._iter_paragraph_emphasis(Paragraph(p, block_item._parent))
                            )
                        except Exception as e:
                            logging.warning(
                                f"Skipping emphasis of a DOCX table paragraph due to: {e}"
                            )
                            continue
                        yield from emphases

    def _iter_table_texts(
        self, table: DocxTable, labels: Mapping[CT_P, str] | None = None
    ) -> Iterator[str]:
        """Generate text of each cell in `table` stripped of leading and trailing whitespace.

        Nested tables are recursed into and their text contributes to the output in depth-first
        pre-order. Empty strings due to empty or whitespace-only cells are dropped.

        `labels` has the auto-numbering label of each paragraph that shows one, see
        `_advance_table_numbering()`.
        """
        labels = labels or {}

        def iter_cell_texts(cell: _Cell) -> Iterator[str]:
            """Generate each text item in `cell` stripped of leading and trailing whitespace.

            This includes paragraphs as well as table cell contents.
            """
            for block_item in cell.iter_inner_content():
                if isinstance(block_item, Paragraph):
                    label = labels.get(block_item._p, "")
                    texts = _iter_paragraph_texts(block_item._p, label)
                    yield from (text.strip() for text in texts)
                # -- can only be a Paragraph or Table so far but more types may come later --
                elif isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
                    block_item, DocxTable
                ):
                    yield from self._iter_table_texts(block_item, labels)

        for row in table.rows:
            tr = row._tr
            for tc in tr.tc_lst:
                # -- vMerge="continue" indicates a spanned cell in a vertical merge --
                if tc.vMerge == "continue":
                    continue
                # -- do not generate empty strings --
                yield from (text for text in iter_cell_texts(_Cell(tc, table)) if text)

    def _paragraph_emphasis(self, paragraph: Paragraph) -> tuple[list[str], list[str]]:
        """[contents, tags] pair describing emphasized text in `paragraph`."""
        iter_p_emph, iter_p_emph_2 = itertools.tee(self._iter_paragraph_emphasis(paragraph))
        return ([e["text"] for e in iter_p_emph], [e["tag"] for e in iter_p_emph_2])

    def _paragraph_link_meta(self, paragraph: Paragraph) -> tuple[list[str], list[str], list[Link]]:
        """Describes hyperlinks in `paragraph`, if any."""
        if not paragraph.hyperlinks:
            return [], [], []

        def iter_paragraph_links() -> Iterator[Link]:
            """Generate `Link` typed-dict for each external link in `paragraph`.

            Word uses hyperlinks for internal "jumps" within the document, as well as for web and
            other external locations. Only generate the external ones.
            """
            p = paragraph._p
            offset = 0
            # -- the items that make up `_paragraph_text()`, so the offsets fit that text --
            for e in _paragraph_text_items(p):
                text = e.text
                start_index = offset
                offset += len(text)
                if isinstance(e, CT_Hyperlink):
                    url = Hyperlink(e, paragraph).url
                    # -- docx hyperlinks include "internal" links, like a table-of-contents
                    # -- (TOC) entry has a jump to the named heading in the document (e.g.
                    # -- '#_Toc147925734'. Such links have a fragment but not an address
                    # -- (URL). Treat those as regular text.
                    if not url:
                        continue
                    # -- all Word hyperlinks should contain text, otherwise they have no
                    # -- visual appearance on the document. Not expected, but technically possible
                    # -- so filter these out too.
                    if not text:
                        continue
                    yield Link(text=text, url=url, start_index=start_index)

        links = list(iter_paragraph_links())
        # -- link["text"] is allowed to be None by the declared type for `Link`, but never will be
        # -- here because such a link is filtered out above. Use empty str to satisfy type-checker.
        link_texts = [link["text"] or "" for link in links]
        link_urls = [link["url"] for link in links]
        return link_texts, link_urls, links

    def _paragraph_metadata(self, paragraph: Paragraph) -> ElementMetadata:
        """ElementMetadata object describing `paragraph`."""
        category_depth = self._parse_category_depth_by_style(paragraph)
        emphasized_text_contents, emphasized_text_tags = self._paragraph_emphasis(paragraph)
        link_texts, link_urls, links = self._paragraph_link_meta(paragraph)
        element_metadata = ElementMetadata(
            category_depth=category_depth,
            emphasized_text_contents=emphasized_text_contents or None,
            emphasized_text_tags=emphasized_text_tags or None,
            filename=self._opts.metadata_file_path,
            last_modified=self._opts.last_modified,
            link_texts=link_texts or None,
            link_urls=link_urls or None,
            links=links or None,
            page_number=self._opts.metadata_page_number,
            # -- `category_depth` is 0 for both `Title` and `Heading 1`, so the style name is the
            # -- only thing that lets a consumer tell a document title from a top-level heading.
            style_name=self._style_name(paragraph),
        )
        element_metadata.detection_origin = "docx"
        return element_metadata

    def _parse_category_depth_by_style(self, paragraph: Paragraph) -> int:
        """Determine category depth from paragraph metadata"""

        style_name = self._style_name(paragraph)
        depth = self._parse_category_depth_by_style_name(style_name)
        if self._style_based_element_type(paragraph) is Title and (
            depth > 0 or style_name.startswith("Heading")
        ):
            return depth

        # Determine category depth from paragraph ilvl xpath
        xpath = paragraph._element.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")
        if xpath:
            return round(float(xpath[0]))

        if depth > 0:
            return depth
        else:
            # Check if category depth can be determined from style ilvl
            return self._parse_category_depth_by_style_ilvl()

    def _style_name(self, paragraph: Paragraph) -> str:
        """Name of the paragraph-style applied to `paragraph`, "Normal" when it has none.

        `Paragraph.style` searches the document's style definitions on every access, and a paragraph
        with no explicit style (most of them) scans all of them for the default. The name depends
        only on the paragraph's style-id, so it is looked up once per style-id.
        """
        style_id = paragraph._p.style
        if style_id not in self._style_names:
            # -- paragraph.style can be None in rare cases, so can style.name. That's going
            # -- to mean default style which is equivalent to "Normal" for our purposes.
            style = paragraph.style
            self._style_names[style_id] = (style and style.name) or "Normal"
        return self._style_names[style_id]

    def _parse_category_depth_by_style_ilvl(self) -> int:
        # TODO(newelh) Parsing category depth by style ilvl is not yet implemented
        return 0

    def _parse_category_depth_by_style_name(self, style_name: str) -> int:
        """Parse category-depth from the style-name of `paragraph`.

        Category depth is 0-indexed and relative to the other element types in the document.
        """

        def _extract_number(suffix: str) -> int:
            parts = suffix.split()
            return int(parts[-1]) - 1 if (parts and parts[-1].isdigit()) else 0

        # Heading styles
        if style_name.startswith("Heading"):
            return _extract_number(style_name)

        if style_name == "Subtitle":
            return 1

        # List styles
        list_prefixes = ("List", "List Bullet", "List Continue", "List Number")
        if style_name.startswith(list_prefixes):
            return _extract_number(style_name)

        # Other styles
        return 0

    def _parse_paragraph_text_for_element_type(self, paragraph: Paragraph) -> Type[Text] | None:
        """Attempt to differentiate the element-type by inspecting the raw text."""
        text = paragraph.text.strip()

        if len(text) < 2:
            return None
        if is_us_city_state_zip(text):
            return Address
        if is_email_address(text):
            return EmailAddress
        if is_possible_narrative_text(text, languages=self._opts.languages):
            return NarrativeText

        return None

    def _style_based_element_type(self, paragraph: Paragraph) -> Type[Text] | None:
        """Element-type for `paragraph` based on its paragraph-style.

        Returns `None` when the style doesn't tell us anything useful, including when it
        is the default "Normal" style.
        """
        # NOTE(robinson) - documentation on built-in styles at the link below:
        # https://python-docx.readthedocs.io/en/latest/user/styles-understanding.html \
        # #paragraph-styles-in-default-template

        style_name = self._style_name(paragraph)

        # NOTE(robinson) - The "Normal" style name will return None since it's not
        # in the mapping. Unknown style names will also return None.
        return STYLE_TO_ELEMENT_MAPPING.get(style_name)

    def _table_emphasis(self, table: DocxTable) -> tuple[list[str], list[str]]:
        """[contents, tags] pair describing emphasized text in `table`."""
        iter_tbl_emph, iter_tbl_emph_2 = itertools.tee(self._iter_table_emphasis(table))
        return ([e["text"] for e in iter_tbl_emph], [e["tag"] for e in iter_tbl_emph_2])


def _row_grid_width(row: _Row) -> int:
    """The number of layout-grid positions `row` declares, without expanding any of them.

    A malformed negative count expands to no positions, so it counts as 0 rather than offsetting
    the positive counts it would otherwise cancel.
    """
    tr = row._tr
    # -- cell spans are normalized to >=1 to match iter_row_cells (gridSpan<=0 still
    # -- expands to one position); leading/trailing omissions charge max(count, 0). --
    cell_positions = sum(max(tc.grid_span, 1) for tc in tr.tc_lst)
    return max(tr.grid_before, 0) + cell_positions + max(tr.grid_after, 0)


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

_OFF_VALUES = frozenset(("0", "false", "off"))

_UNWRAPPED_TAGS = frozenset(
    _W + tag for tag in ("ins", "moveTo", "customXml", "smartTag", "fldSimple", "dir", "bdo")
)

# -- what can hold the runs of a field that python-docx or `_unwrap_nested_content()` gets to --
_FIELD_PARENT_TAGS = _UNWRAPPED_TAGS | {_W + "p", _W + "sdtContent"}

# -- each match is (quoted, bare); a quoted argument can hold an escaped quote or backslash --
_FIELD_TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"?|([^\s"]+)')

_UNLINKABLE_CONTENT_XPATH = etree.XPath(
    "boolean(.//w:hyperlink | .//w:txbxContent | .//w:drawing | .//w:pict)", namespaces=nsmap
)


def _link_hyperlink_fields(part: DocumentPart | HeaderPart | FooterPart) -> None:
    """Turn each link stored as a `HYPERLINK` field into a `w:hyperlink`, in place.

    Word reads a link from either form, but python-docx only knows `w:hyperlink`, so the URL of a
    field was lost. A field is a `w:fldSimple` element or, as Word writes it, a series of runs: a
    "begin" mark, the instruction, a "separate" mark, the text of the link and an "end" mark.

    A field stays as it is when it is a jump within the document, when it does not end in the same
    paragraph, when it is inside or around another link, or when it holds a text box or a picture.
    A picture partitioner looks for pictures in `paragraph.runs`, which leaves out the runs of a
    link. A field written as runs also stays as it is when it holds another field. So does a field
    in a paragraph with a rendered page-break, because python-docx looks only at the runs directly
    in the paragraph to tell whether there is text before or after the break.
    """
    root = part.element
    split_paragraphs = {
        next(e.iterancestors(_W + "p"), None) for e in root.iter(_W + "lastRenderedPageBreak")
    }

    def is_split(e: etree._Element) -> bool:
        return next(e.iterancestors(_W + "p"), None) in split_paragraphs

    for field in root.xpath(".//w:fldSimple"):
        if not is_split(field):
            _link_field_result(part, field.get(_W + "instr") or "", list(field))
    for begin in root.xpath('.//w:r[w:fldChar/@w:fldCharType="begin"]'):
        if begin.getparent().tag not in _FIELD_PARENT_TAGS or is_split(begin):
            continue
        if field := _read_complex_field(begin):
            _link_field_result(part, *field)


def _read_complex_field(begin: etree._Element) -> tuple[str, list[etree._Element]] | None:
    """The instruction and the result of the field that starts in the run `begin`.

    `None` when its marks are not in sibling runs of their own or another field starts inside it.
    """
    instruction: list[str] = []
    result: list[etree._Element] | None = None
    for e in itertools.chain([begin], begin.itersiblings()):
        if e.tag in (_W + "del", _W + "moveFrom"):
            continue
        marks = [mark.get(_W + "fldCharType") for mark in e.iter(_W + "fldChar")]
        if marks:
            if len(marks) > 1 or e.tag != _W + "r" or (marks[0] == "begin" and e is not begin):
                return None
            if marks[0] == "separate":
                result = []
                continue
            if marks[0] == "end":
                return "".join(instruction), result or []
        if result is None:
            instruction.extend(text.text or "" for text in e.iter(_W + "instrText"))
        else:
            result.append(e)
    return None


def _link_field_result(
    part: DocumentPart | HeaderPart | FooterPart, instruction: str, result: list[etree._Element]
) -> None:
    """Enclose `result` in a `w:hyperlink` when `instruction` is a link to an external address."""
    target = _parse_hyperlink_instruction(instruction)
    if target is None or not result:
        return
    if any(e.tag == _W + "hyperlink" or _UNLINKABLE_CONTENT_XPATH(e) for e in result):
        return
    if next(result[0].iterancestors(_W + "hyperlink"), None) is not None:
        return
    address, fragment = target
    # -- `part.relate_to()` looks at every relationship of the part to find a free id, which is slow
    # -- when it holds thousands of links --
    r_id = f"field:{address}"
    if r_id not in part.rels:
        part.rels.add_relationship(RT.HYPERLINK, address, r_id, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    if fragment:
        hyperlink.set(qn("w:anchor"), fragment)
    result[0].addprevious(hyperlink)
    hyperlink.extend(result)


def _parse_hyperlink_instruction(instruction: str) -> tuple[str, str] | None:
    r"""The (address, fragment) in e.g. ` HYPERLINK "https://a.com/b" \l "part-2" \o "A tip" `.

    `None` for any other field and for a link with no address, which is a jump in the document.
    """
    tokens = iter(_FIELD_TOKEN_RE.findall(instruction))
    if next(tokens, ("", ""))[1].upper() != "HYPERLINK":
        return None
    address = fragment = ""
    for quoted, bare in tokens:
        if bare.startswith("\\"):
            # -- of the switches, only these are followed by a value. The last three format the
            # -- result of any field: Word's Insert Field dialog adds `\* MERGEFORMAT`. --
            if (switch := bare[1:].lower()) in ("l", "o", "t", "*", "#", "@"):
                value = "".join(next(tokens, ("", "")))
                fragment = value if switch == "l" else fragment
        elif not address:
            address = re.sub(r'\\([\\"])', r"\1", quoted) or bare
    return (address, fragment) if address else None


def _render_legacy_form_fields(root: BaseOxmlElement) -> None:
    """Expose an uncached check box or drop-down list at its position in the surrounding text."""
    for settings in root.xpath(
        './/w:r/w:fldChar[@w:fldCharType="begin"]/w:ffData/*[self::w:checkBox or self::w:ddList]'
    ):
        begin = settings.getparent().getparent()
        is_checkbox = settings.tag == _W + "checkBox"
        if not _is_uncached_form_field(begin, "FORMCHECKBOX" if is_checkbox else "FORMDROPDOWN"):
            continue
        marker = etree.Element(_W + "t")
        marker.text = _checkbox_mark(settings) if is_checkbox else _selected_item(settings)
        begin.addnext(marker)


def _checkbox_mark(checkbox: etree._Element) -> str:
    """The state of a legacy check box as a character."""
    # Word uses the default only when the user has not set a current state.
    state = checkbox.find(_W + "checked")
    if state is None:
        state = checkbox.find(_W + "default")
    checked = state is not None and state.get(_W + "val") not in _OFF_VALUES
    return "☒" if checked else "☐"


def _selected_item(dropdown: etree._Element) -> str:
    """The item a legacy drop-down list shows.

    That is the one the user selected, else the default one and without either the first one. As in
    ISO/IEC 29500-1, an index that is not in the list is ignored.
    """
    items = [item.get(_W + "val") or "" for item in dropdown.findall(_W + "listEntry")]
    for tag in ("result", "default"):
        selection = dropdown.find(_W + tag)
        index = "" if selection is None else selection.get(_W + "val") or ""
        # -- `int()` raises on thousands of digits --
        if index.isdecimal() and len(index) < 10 and int(index) < len(items):
            return items[int(index)]
    return items[0] if items else ""


def _is_uncached_form_field(begin: etree._Element, field_type: str) -> bool:
    """Check the instruction and existing result up to the end of this complex field."""

    def following_tokens() -> Iterator[etree._Element]:
        yield from begin.itersiblings()
        for sibling in begin.getparent().itersiblings():
            tokens = etree.iterwalk(sibling, events=("start",))
            for _, token in tokens:
                if token.tag in (_W + "del", _W + "moveFrom"):
                    tokens.skip_subtree()
                else:
                    yield token

    instructions = []
    for token in following_tokens():
        if token.tag == _W + "instrText":
            instructions.append(token.text or "")
        elif token.tag == _W + "t" and (token.text or "").strip():
            return False
        elif token.tag == _W + "fldChar":
            kind = token.get(_W + "fldCharType")
            if kind == "begin":
                return False
            if kind == "end":
                instruction = "".join(instructions).split()
                return bool(instruction) and instruction[0].upper() == field_type
    return False


def _unwrap_nested_content(root: BaseOxmlElement) -> None:
    """Replace each wrapper element under `root` with its content, in place.

    python-docx reads only the `w:p` and `w:tbl` children of the body, a cell, a header or a
    footer, and only the runs and hyperlinks directly inside a paragraph. Content one level deeper
    is skipped. That covers:

    - content controls (`w:sdt`), which hold paragraphs, tables, rows, cells or runs in
      `w:sdtContent`;
    - insertions and moves made with track changes on (`w:ins`, `w:moveTo`);
    - custom XML, smart tags, simple fields (`w:fldSimple`, which holds a caption's `SEQ`
      number) and bidirectional spans (`w:dir`, `w:bdo`).

    Deleted and moved-away content (`w:del`, `w:moveFrom`) is left where it is, where python-docx
    skips it, so the text read is what Word shows once all revisions are accepted.

    Two content controls keep their old treatment: the automatic table of contents stays unread,
    and a control still showing its placeholder text is dropped, since that text only tells the
    reader what to enter.
    """
    for wrapper in list(root.iter(_W + "sdt", *_UNWRAPPED_TAGS)):
        parent = wrapper.getparent()
        if parent is None:
            continue
        if wrapper.tag == _W + "sdt":
            children = _content_control_children(wrapper)
        else:
            children = list(wrapper)
        if children is None:
            continue
        index = parent.index(wrapper)
        parent[index : index + 1] = children


def _remove_deleted_rows(root: BaseOxmlElement) -> None:
    """Remove each table row that was deleted with track changes on, in place.

    Word keeps such a row until the change is accepted and marks it with a `w:del` in its row
    properties. python-docx skips the deleted text in its cells but not the row, which would be read
    as an empty one. A table whose rows were all deleted is removed with them.
    """
    tables: dict[etree._Element, None] = {}
    for tr in root.xpath(".//w:tr[w:trPr/w:del]"):
        _start_vertical_merges_in_next_row(tr)
        tbl = tr.getparent()
        tbl.remove(tr)
        tables[tbl] = None
    for tbl in tables:
        if tbl.tag == _W + "tbl" and tbl.find(_W + "tr") is None:
            tbl.getparent().remove(tbl)


def _start_vertical_merges_in_next_row(tr: CT_Row) -> None:
    """Make each vertical merge that starts in `tr` start in the row below, in place.

    Without its first row the rest of the merge would be read as part of the cell above it.
    """

    def cells_with_offset(tr: CT_Row) -> Iterator[tuple[int, CT_Tc]]:
        offset = tr.grid_before
        for tc in tr.tc_lst:
            yield offset, tc
            offset += max(tc.grid_span, 1)

    next_tr = next(tr.itersiblings(_W + "tr"), None)
    if next_tr is None:
        return
    try:
        starts = {offset for offset, tc in cells_with_offset(tr) if tc.vMerge == "restart"}
        for offset, tc in cells_with_offset(next_tr) if starts else ():
            if offset in starts and tc.vMerge == "continue":
                tc.vMerge = "restart"
    except Exception as e:
        # -- e.g. a `w:gridSpan` value that is not a number --
        logging.warning(f"Leaving the vertical merges of a deleted DOCX table row as is: {e}")


def _unwrap_ruby_base(root: BaseOxmlElement) -> None:
    """Keep the visible base of East Asian ruby text where python-docx can read it.

    A run's ``w:ruby`` contains pronunciation in ``w:rt`` and the corresponding document
    text in ``w:rubyBase``. python-docx ignores both. Lift the base runs' content into the
    enclosing run, retaining inline text, tabs and breaks without duplicating pronunciation.
    The enclosing run's formatting applies; separate base-run formatting is not resolved.
    """
    for ruby in reversed(list(root.iter(_W + "ruby"))):
        parent = ruby.getparent()
        base = ruby.find(_W + "rubyBase")
        if parent is None or base is None:
            continue
        children = [
            child for run in base.findall(_W + "r") for child in run if child.tag != _W + "rPr"
        ]
        index = parent.index(ruby)
        parent[index : index + 1] = children


def _render_equations(root: BaseOxmlElement) -> None:
    """Replace each equation in a paragraph with a run that holds it as LaTeX.

    Word stores an equation as `m:oMath` beside the runs of its paragraph, and a display equation
    as one or more `m:oMath` in an `m:oMathPara`. python-docx skips both.
    """
    for math in list(root.iter(qn("m:oMathPara"), qn("m:oMath"))):
        parent = math.getparent()
        if parent is None or parent.tag not in (qn("w:p"), qn("w:hyperlink")):
            continue
        equations = [math] if math.tag == qn("m:oMath") else math.findall(qn("m:oMath"))
        run = OxmlElement("w:r")
        run.text = "\n".join(_latex(equation) for equation in equations)
        parent.replace(math, run)


def _render_breaks_between_words(root: BaseOxmlElement) -> None:
    """Turn a page or column break into a line break where it would otherwise join two words.

    python-docx reads a line break as a newline but a page or column break as nothing. The words
    are apart already where the paragraph is split into elements, which happens only in the document
    body: at a rendered page-break in a run, or after a hyperlink that contains one.
    """
    breaks = root.xpath('.//w:r/w:br[@w:type="page" or @w:type="column"]')
    # -- A break in nested shapes is in several paragraphs. Only the outermost one whose text has it
    # -- is read, so that one decides. It comes before the paragraphs in it. --
    decided: set[BaseOxmlElement] = set()
    for p in dict.fromkeys(p for br in breaks for p in br.xpath("ancestor::w:p")):
        is_in_body = p.getparent().tag == qn("w:body")
        # -- the items that make up the text of `p`, in order, see `_paragraph_text()` --
        items = _paragraph_text_items(p)
        # -- the last break since the last character, when that character is part of a word --
        after_word, break_ = False, None
        page_break_in_link = None
        for e in _iter_run_contents(p, items, *_RUN_TEXT_TAGS, qn("w:lastRenderedPageBreak")):
            if page_break_in_link is not None and page_break_in_link not in e.iterancestors():
                after_word, break_, page_break_in_link = False, None, None
            if e.tag == qn("w:lastRenderedPageBreak"):
                parent = e.getparent().getparent()
                if is_in_body and parent is p:
                    after_word, break_ = False, None
                elif is_in_body and parent.tag == qn("w:hyperlink") and parent.getparent() is p:
                    page_break_in_link = parent
            elif text := str(e):
                if break_ is not None and not text[0].isspace():
                    del break_.attrib[qn("w:type")]
                after_word, break_ = not text[-1].isspace(), None
            elif e.tag == qn("w:br") and e not in decided:
                decided.add(e)
                if after_word:
                    break_ = e


_LATEX_ESCAPES = str.maketrans(
    {
        "\\": "\\backslash ",
        "^": "\\text{\\textasciicircum}",
        "~": "\\sim ",
        **{char: f"\\{char}" for char in "{}%#&_$"},
    }
)

_LATEX_FUNCTIONS = frozenset(
    [
        "arccos",
        "arcsin",
        "arctan",
        "arg",
        "cos",
        "cosh",
        "cot",
        "coth",
        "csc",
        "deg",
        "det",
        "dim",
        "exp",
        "gcd",
        "hom",
        "inf",
        "ker",
        "lg",
        "lim",
        "liminf",
        "limsup",
        "ln",
        "log",
        "max",
        "min",
        "Pr",
        "sec",
        "sin",
        "sinh",
        "sup",
        "tan",
        "tanh",
    ]
)

_LATEX_ACCENTS = {
    "\u0300": "grave",
    "\u0301": "acute",
    "\u0302": "hat",
    "\u0303": "tilde",
    "\u0304": "bar",
    "\u0305": "overline",
    "\u0306": "breve",
    "\u0307": "dot",
    "\u0308": "ddot",
    "\u030a": "mathring",
    "\u030c": "check",
    "\u20d6": "overleftarrow",
    "\u20d7": "vec",
    "\u20db": "dddot",
    "\u20e1": "overleftrightarrow",
    "\u20ee": "underleftarrow",
    "\u20ef": "underrightarrow",
    # -- LibreOffice and pandoc write these in place of the combining mark --
    "`": "grave",
    "´": "acute",
    "^": "hat",
    "~": "tilde",
    "‾": "bar",
    "˘": "breve",
    "˙": "dot",
    "¨": "ddot",
    "ˇ": "check",
}

_LATEX_GROUP_CHARS = {
    ("⏟", "bot"): "underbrace",
    ("⏞", "top"): "overbrace",
    ("→", "bot"): "underrightarrow",
    ("→", "top"): "overrightarrow",
    ("←", "bot"): "underleftarrow",
    ("←", "top"): "overleftarrow",
    ("↔", "bot"): "underleftrightarrow",
    ("↔", "top"): "overleftrightarrow",
}


def _latex(e: etree._Element) -> str:
    """The LaTeX of Office Math element `e`, with each symbol kept as the character Word stores.

    An element that has no LaTeX form here, such as a box, gives the content of its children.
    """
    tag = e.tag.rpartition("}")[2] if isinstance(e.tag, str) else ""

    def args(name: str) -> list[str]:
        return [_latex(child) for child in e.findall(qn(f"m:{name}"))]

    def arg(name: str) -> str:
        return "".join(args(name))

    def prop(name: str, default: str) -> str:
        """The value of property `name` of `e`. Word leaves out one that has its default value."""
        value = e.find(f"{qn(f'm:{tag}Pr')}/{qn(f'm:{name}')}")
        return default if value is None else value.get(qn("m:val"), "")

    def with_scripts(base: str, sub: str = "", sup: str = "") -> str:
        # -- LaTeX rejects a second script on the same base --
        base = f"{{{base}}}" if "_" in base or "^" in base else base or "{}"
        return base + (f"_{{{sub}}}" if sub else "") + (f"^{{{sup}}}" if sup else "")

    def is_brace(base: str) -> bool:
        """True when `base`, the LaTeX of `m:e`, is a brace without a label, and nothing else."""
        content = [c for c in e.iterfind(f"{qn('m:e')}/*") if not c.tag.endswith("Pr")]
        if len(content) != 1 or not base.startswith(("\\underbrace{", "\\overbrace{")):
            return False
        limit = content[0].find(qn("m:lim"))
        return content[0].tag == qn("m:groupChr") or (
            limit is not None and "".join(limit.itertext()).strip() in ("⏟", "⏞")
        )

    # -- a tracked deletion of the structure itself, where the runs in it are deleted too --
    if e.find(f"{qn(f'm:{tag}Pr')}/{qn('m:ctrlPr')}/{qn('w:del')}") is not None:
        return ""

    match tag:
        case "t":
            text = e.text or ""
            ancestors = [a.tag for a in e.iterancestors() if a.tag != qn("w:ins")]
            if text.strip() in _LATEX_FUNCTIONS and qn("m:fName") in ancestors:
                return f"\\{text.strip()}"
            text = text.translate(_LATEX_ESCAPES)
            # -- `&` in a row of an equation array is an alignment point, as it is in LaTeX --
            is_row_text = ancestors[:3] == [qn("m:r"), qn("m:e"), qn("m:eqArr")]
            return text.replace("\\&", "&") if is_row_text else text
        case "br":
            return "\n"
        case "del" | "moveFrom":  # -- tracked deletions, unread here as in the paragraph --
            return ""
        case "f" if prop("type", "bar") == "noBar":
            return f"{{{arg('num')} \\atop {arg('den')}}}"
        case "f":
            return f"\\frac{{{arg('num')}}}{{{arg('den')}}}"
        case "rad":
            hide_degree = e.find(f"{qn('m:radPr')}/{qn('m:degHide')}")
            degree_hidden = (
                hide_degree is not None and hide_degree.get(qn("m:val")) not in _OFF_VALUES
            )
            degree = "" if degree_hidden else arg("deg")
            degree = f"{{{degree}}}" if "]" in degree else degree
            return "\\sqrt" + (f"[{degree}]" if degree else "") + f"{{{arg('e')}}}"
        case "sSub" | "sSup" | "sSubSup":
            return with_scripts(arg("e"), arg("sub"), arg("sup"))
        case "sPre":
            return with_scripts("", arg("sub"), arg("sup")) + arg("e")
        case "limLow" | "limUpp":
            base, limit = arg("e"), arg("lim")
            script, brace, stack = ("_", "⏟", "under") if tag == "limLow" else ("^", "⏞", "over")
            if not limit:
                return base
            if limit == brace:
                return f"\\{stack}brace{{{base}}}"
            # -- the limit of an operator and the label of a brace are scripts on the command --
            if base[:1] == "\\" and base[1:] in _LATEX_FUNCTIONS or is_brace(base):
                return f"{base}{script}{{{limit}}}"
            return f"\\{stack}set{{{limit}}}{{{base}}}"
        case "nary":
            # -- a hidden limit can still hold content --
            sub, sup = (
                arg(name) if prop(f"{name}Hide", "0") in _OFF_VALUES else ""
                for name in ("sub", "sup")
            )
            return with_scripts(prop("chr", "∫"), sub, sup) + f" {arg('e')}"
        case "func":
            return f"{arg('fName')} {arg('e')}"
        case "d":
            begin, separator, end = (
                prop(name, default).translate(_LATEX_ESCAPES)
                for name, default in (("begChr", "("), ("sepChr", "|"), ("endChr", ")"))
            )
            return begin + separator.join(args("e")) + end
        case "acc":
            char = prop("chr", "\u0302")
            if not char:
                return arg("e")
            command = _LATEX_ACCENTS.get(char, f"overset{{{char.translate(_LATEX_ESCAPES)}}}")
            return f"\\{command}{{{arg('e')}}}"
        case "groupChr":
            char, position = prop("chr", "⏟"), prop("pos", "bot")
            if not char:
                return arg("e")
            stack = "overset" if position == "top" else "underset"
            stack += f"{{{char.translate(_LATEX_ESCAPES)}}}"
            command = _LATEX_GROUP_CHARS.get((char, position), stack)
            return f"\\{command}{{{arg('e')}}}"
        case "phant" if prop("show", "1") in ("0", "off", "false"):
            return ""
        case "bar":
            line = "overline" if prop("pos", "bot") == "top" else "underline"
            return f"\\{line}{{{arg('e')}}}"
        case "m" | "eqArr":
            environment, rows = ("matrix", args("mr")) if tag == "m" else ("aligned", args("e"))
            return f"\\begin{{{environment}}}" + " \\\\ ".join(rows) + f"\\end{{{environment}}}"
        case "mr":
            return " & ".join(args("e"))
        case _:
            return "".join(_latex(child) for child in e)


def _content_control_children(sdt: BaseOxmlElement) -> list[BaseOxmlElement] | None:
    """The elements to put in place of content control `sdt`, or None to leave it as it is.

    `w:showingPlcHdr` is an on/off flag: present without a value, or with any value but "0",
    "false" or "off", it is on.
    """
    properties = sdt.find(_W + "sdtPr")
    if properties is not None:
        placeholder_flag = properties.find(_W + "showingPlcHdr")
        if placeholder_flag is not None and placeholder_flag.get(_W + "val") not in _OFF_VALUES:
            return []
        gallery = properties.find(f"{_W}docPartObj/{_W}docPartGallery")
        if gallery is not None and gallery.get(_W + "val") == "Table of Contents":
            return None
    content = sdt.find(_W + "sdtContent")
    return [] if content is None else list(content)


# ================================================================================================
# SUB-PARTITIONERS
# ================================================================================================


def _paragraph_pages(paragraph: Paragraph) -> Iterator[tuple[Paragraph | None, Paragraph | None]]:
    """Yield the text and picture fragments for each page of the original paragraph.

    python-docx can omit a fragment containing only a hyperlink, AlternateContent, or VML. Its
    public fragments (plus hyperlink-only sides around a rendered page break) are the picture
    reader's contract. Preserve boxes on the omitted side for the block reader, using the same cut
    and hyperlink boundaries. Only table anchors contribute text from an omitted side. Pictures
    follow the public/hyperlink fragments.
    """
    while paragraph.contains_page_break:
        page_break = paragraph.rendered_page_breaks[0]
        # -- python-docx looks only at the runs directly in the paragraph to tell whether there
        # -- is content before or after the page-break, so it misses a hyperlink there --
        lrpb = paragraph._p.lastRenderedPageBreaks[0]
        preceding = page_break.preceding_paragraph_fragment
        if not preceding and lrpb.xpath("./parent::w:r/preceding-sibling::w:hyperlink"):
            preceding = Paragraph(lrpb.preceding_fragment_p, paragraph._parent)
        text = preceding
        if preceding is None and next(paragraph._p.iter(_W + "txbxContent"), None) is not None:
            text = Paragraph(page_break._element.preceding_fragment_p, paragraph._parent)
        yield text, preceding

        following = page_break.following_paragraph_fragment
        if not following and lrpb.xpath("./parent::w:r/following-sibling::w:hyperlink"):
            following = Paragraph(lrpb.following_fragment_p, paragraph._parent)
        if following is None:
            text = (
                Paragraph(page_break._element.following_fragment_p, paragraph._parent)
                if next(paragraph._p.iter(_W + "txbxContent"), None) is not None
                else None
            )
            yield text, None
            return
        paragraph = following
    yield paragraph, paragraph


def _remove_struck_text(root: Any) -> None:
    """Remove explicitly struck run text while retaining structural and drawing content."""
    text_tags = {
        qn(tag) for tag in ("w:t", "w:tab", "w:ptab", "w:cr", "w:noBreakHyphen", "w:softHyphen")
    }
    for run in root.xpath(".//w:r[w:rPr/w:strike or w:rPr/w:dstrike]"):
        marks = run.xpath("./w:rPr/w:strike | ./w:rPr/w:dstrike")
        if not any(mark.get(qn("w:val"), "true") in ("true", "1", "on") for mark in marks):
            continue
        for child in list(run):
            line_break = child.tag == qn("w:br") and child.get(qn("w:type"), "textWrapping") == (
                "textWrapping"
            )
            if child.tag in text_tags or line_break:
                run.remove(child)


def _paragraph_text(paragraph: Paragraph) -> str:
    """The text of `paragraph` that becomes element text: its runs, hyperlinks and inline runs.

    The runs of an inline shape in a text box that `paragraph` anchors belong instead to the
    paragraph of the text box that holds the shape in one of its runs.
    """
    p = paragraph._p
    items = _paragraph_text_items(p)
    return "".join(str(e) for e in _iter_run_contents(p, items, *_RUN_TEXT_TAGS))


# -- the children of a run that python-docx reads as text, a page or column break as "" --
_RUN_TEXT_TAGS = tuple(
    qn(tag) for tag in ("w:t", "w:tab", "w:ptab", "w:br", "w:cr", "w:noBreakHyphen")
)


def _iter_run_contents(
    p: CT_P, items: Iterable[BaseOxmlElement], *tags: str
) -> Iterator[BaseOxmlElement]:
    """Generate each child with one of `tags` of the runs and hyperlinks `items`, in reading order.

    A run can have text or a break before and after an inline shape in it, so the text of the shape
    goes between them.
    """
    runs = {r for item in items for r in item.xpath("self::w:r | w:r")}
    return (e for e in p.iter(*tags) if e.getparent() in runs)


def _iter_table_paragraphs(tbl: CT_Tbl) -> Iterator[CT_P]:
    """Generate each cell paragraph in `tbl` (including nested tables) and its text boxes."""
    for tr in tbl.iterchildren(qn("w:tr")):
        for tc in tr.iterchildren(qn("w:tc")):
            if tc.vMerge == "continue":
                continue
            for block in tc.iterchildren(qn("w:p"), qn("w:tbl")):
                if isinstance(block, CT_Tbl):
                    yield from _iter_table_paragraphs(block)
                else:
                    yield from _iter_with_text_box_paragraphs(block)


def _iter_paragraph_texts(p: CT_P, label: str = "") -> Iterator[str]:
    """Generate the text of `p`, then that of each paragraph in the text boxes anchored in it.

    It is the text of `_paragraph_text()`, with a space added where the text of an inline shape
    would otherwise join the word before or after it. `label`, the auto-numbering label of `p` when
    it shows one, goes in front of the text of `p` only.
    """
    for paragraph in _iter_with_text_box_paragraphs(p):
        items = _paragraph_text_items(paragraph)
        contents = (e for e in _iter_run_contents(paragraph, items, *_RUN_TEXT_TAGS) if str(e))
        text = ""
        # -- the paragraphs of an inline shape are its own --
        for _, part in itertools.groupby(contents, key=lambda e: next(e.iterancestors(qn("w:p")))):
            part_text = "".join(str(e) for e in part)
            joins_words = text and not (text[-1].isspace() or part_text[0].isspace())
            text += f" {part_text}" if joins_words else part_text
        yield f"{label} {text.strip()}" if label else text
        label = ""


def _iter_with_text_box_paragraphs(p: CT_P, *, include_box_tables: bool = False) -> Iterator[CT_P]:
    """Generate `p`, then each paragraph (and optionally box-table cell) in its text boxes."""
    yield p
    for text_box in _text_boxes(p):
        for block in text_box.iterchildren(qn("w:p"), qn("w:tbl")):
            if isinstance(block, CT_Tbl):
                if include_box_tables and not any(
                    ancestor.tag in (_W + "del", _W + "moveFrom")
                    for ancestor in block.iterancestors()
                ):
                    yield from _iter_table_paragraphs(block)
                continue
            yield from _iter_with_text_box_paragraphs(block, include_box_tables=include_box_tables)


def _text_boxes(p: CT_P) -> list[etree._Element]:
    """The `w:txbxContent` element of each text box anchored in `p`, in document order.

    Inline DrawingML boxes containing only paragraphs contribute their runs to the text of `p`.
    Inline DrawingML boxes containing tables are walked separately only when `p` can emit box
    tables as `Table` elements (body paragraphs and their non-table boxes). Each nested box is
    read with the paragraph that anchors it.
    """
    return _TEXT_BOXES_XPATH(p, depth=_text_box_depth(p), extract_box_tables=_emits_box_tables(p))


def _paragraph_text_items(p: CT_P) -> list[BaseOxmlElement]:
    """Runs and hyperlinks whose text belongs directly to `p`."""
    return _PARAGRAPH_TEXT_XPATH(
        p, depth=_text_box_depth(p), extract_box_tables=_emits_box_tables(p)
    )


def _emits_box_tables(p: CT_P) -> bool:
    """True when tables in text boxes anchored in `p` are emitted as separate `Table` elements."""
    return bool(_EMITS_BOX_TABLES_XPATH(p))


def _has_numbering_outside_text_boxes(p: CT_P) -> bool:
    """Ignore numbering owned by a separately emitted box or its alternate representation."""
    if "<w:numPr>" not in p.xml:
        return False
    boxes = set(_text_boxes(p))
    if not boxes:
        return True
    return any(boxes.isdisjoint(num_pr.iterancestors()) for num_pr in _NUMBERING_XPATH(p))


def _text_box_depth(p: CT_P) -> int:
    """The number of text boxes `p` is nested in, 0 for a paragraph that is not in a text box."""
    return int(_TEXT_BOX_DEPTH_XPATH(p))


# NOTE(tanishqbaweja): `$depth` is the number of text boxes the paragraph is nested in, so a text
# box at that depth is anchored in the paragraph itself, not in one of its text boxes.
#
# Inline boxes that contain tables have block content. Their paragraphs and tables are emitted
# together. Other inline shapes contribute their runs to the surrounding paragraph.
#
# `_PARAGRAPH_TEXT_XPATH` leaves out an inline shape in a run of a child paragraph of a text box at
# that depth. The box paragraph emits the shape's runs. Inline shapes in tables and hyperlinks
# that the box traversal skips still contribute to the anchor text. So do inline shapes in a
# fallback-only paragraph box. Word normally duplicates the selected DrawingML box in its
# VML Fallback, so the paragraph-only walker skips that copy.
_TEXT_BOX_NAMESPACES = {
    **nsmap,
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
}
_MC = "{" + _TEXT_BOX_NAMESPACES["mc"] + "}"
_TABLE_CHOICE_NAMESPACES = frozenset(
    {
        nsmap["w"],
        "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
    }
)

_HIDDEN_BOX_TABLES = etree.XPath(
    ".//w:tbl[ancestor::w:txbxContent][ancestor::w:del | ancestor::w:moveFrom]",
    namespaces=_TEXT_BOX_NAMESPACES,
)
_TABLE_BOX_ALTERNATES = etree.XPath(
    ".//w:txbxContent[w:tbl]/ancestor::mc:AlternateContent[ancestor::w:r]",
    namespaces=_TEXT_BOX_NAMESPACES,
)

_BRANCH_HAS_VISIBLE_BOX = etree.XPath(
    "boolean(.//w:txbxContent[not(ancestor::w:del | ancestor::w:moveFrom)]"
    "[count(ancestor::mc:Fallback) = $depth])",
    namespaces=_TEXT_BOX_NAMESPACES,
)


def _box_table_anchors(body: BaseOxmlElement) -> set[CT_P]:
    """Body paragraphs whose shapes contain tables, including tables in nested boxes."""
    return set(body.xpath(".//w:txbxContent[.//w:tbl]/ancestor::w:p[parent::w:body]"))


def _prepared_box_table_paragraph(p: CT_P) -> CT_P:
    """Return a detached copy of `p` with box-table alternatives resolved."""
    prepared = copy.deepcopy(p)
    _prepare_text_box_tables(prepared, p.nsmap)
    return prepared


def _prepare_text_box_tables(p: CT_P, anchor_namespaces: dict[str | None, str]) -> None:
    """Resolve alternate representations of a box table before reading its paragraphs or cells.

    Word and Pages can store the same box in multiple branches. Unwrap one representation so
    paragraph text, numbering and tables all read the same XML. A Choice whose Requires
    namespaces are all supported is selected even when it contains no text box, so Fallback
    content is not exposed when the supported representation differs. Alternatives without a
    table in any descendant box keep the paragraph walker's original Choice and Fallback rules.
    """
    # Inline shapes contribute descendant runs to their anchor. Remove revision-hidden box
    # tables here so those cell runs are invisible to both the anchor and the block walker.
    for table in _HIDDEN_BOX_TABLES(p):
        table.getparent().remove(table)

    # Resolve inner alternatives first so an outer branch sees the nested content we retained.
    for alternate in reversed(_TABLE_BOX_ALTERNATES(p)):
        selected = None
        enclosing_fallbacks = sum(1 for _ in alternate.iterancestors(_MC + "Fallback"))
        for branch in alternate.iterchildren(_MC + "Choice", _MC + "Fallback"):
            is_fallback = branch.tag == _MC + "Fallback"
            if not is_fallback:
                # A detached fragment can lose inherited prefixes used only in Requires.
                # A local binding on the Choice still takes precedence.
                requires = branch.get("Requires", "").split()
                if requires and all(
                    branch.nsmap.get(name, anchor_namespaces.get(name)) in _TABLE_CHOICE_NAMESPACES
                    for name in requires
                ):
                    selected = branch
                    break
            # A box inside a nested paragraph-only Fallback is skipped by the paragraph walker.
            if not _BRANCH_HAS_VISIBLE_BOX(branch, depth=enclosing_fallbacks + is_fallback):
                continue
            if is_fallback:
                selected = branch
                continue
            # Keep the first readable Choice if the producer has no box in its Fallback.
            if selected is None:
                selected = branch
        if selected is not None:
            for child in list(selected):
                alternate.addprevious(child)
            alternate.getparent().remove(alternate)


_WP = "{" + nsmap["wp"] + "}"
_DELETED_TAGS = frozenset({_W + "del", _W + "moveFrom"})
_ALTERNATE_BRANCH_TAGS = (_MC + "Choice", _MC + "Fallback")


def _branch_has_direct_box(branch: etree._Element) -> bool:
    """True when `branch` has a non-deleted `w:txbxContent` outside nested `mc:Fallback`."""
    stack = list(branch)
    while stack:
        elem = stack.pop()
        tag = elem.tag
        if tag in _DELETED_TAGS or tag == _MC + "Fallback":
            continue
        if tag == _W + "txbxContent":
            return True
        stack.extend(elem)
    return False


def _in_selected_box_branch(context: Any) -> bool:
    """Select the first box-bearing choice once per AlternateContent in this XPath evaluation."""
    for branch in context.context_node.iterancestors(*_ALTERNATE_BRANCH_TAGS):
        alternate = branch.getparent()
        if alternate is None or alternate.tag != _MC + "AlternateContent":
            continue
        cache = context.eval_context
        if alternate not in cache:
            cache[alternate] = next(
                (
                    choice
                    for choice in alternate.iterchildren(_MC + "Choice")
                    if _branch_has_direct_box(choice)
                ),
                None,
            )
        selected = cache[alternate]
        if selected is not None and branch is not selected:
            return False
    return True


def _select_inline_alternate_branch(
    alternate: etree._Element,
    cache: dict[Any, Any],
) -> etree._Element | None:
    """Select one active branch of an `mc:AlternateContent` inside an inline shape.

    Prefers the first `mc:Choice` that supplies a usable (non-deleted) text box. When no
    `mc:Choice` supplies one, selects `mc:Fallback` if it supplies a usable box, then falls back
    to the first `mc:Choice` with visible run text before `mc:Fallback`.
    """
    key = ("inline", alternate)
    if key in cache:
        return cache[key]

    choices = list(alternate.iterchildren(_MC + "Choice"))
    fallback = alternate.find(_MC + "Fallback")

    def branch_has_usable_box(branch: etree._Element) -> bool:
        stack = list(branch)
        while stack:
            elem = stack.pop()
            tag = elem.tag
            if tag in _DELETED_TAGS:
                continue
            if tag == _W + "txbxContent":
                return True
            if tag == _MC + "AlternateContent":
                nested = _select_inline_alternate_branch(elem, cache)
                if nested is not None:
                    stack.append(nested)
                continue
            stack.extend(elem)
        return False

    def branch_has_visible_run(branch: etree._Element) -> bool:
        stack = list(branch)
        while stack:
            elem = stack.pop()
            tag = elem.tag
            if tag in _DELETED_TAGS:
                continue
            if tag == _W + "r" and any(child.tag in _RUN_TEXT_TAGS for child in elem):
                return True
            if tag == _MC + "AlternateContent":
                nested = _select_inline_alternate_branch(elem, cache)
                if nested is not None:
                    stack.append(nested)
                continue
            stack.extend(elem)
        return False

    selected = next((c for c in choices if branch_has_usable_box(c)), None)
    if selected is None and fallback is not None and branch_has_usable_box(fallback):
        selected = fallback
    if selected is None:
        selected = next((c for c in choices if branch_has_visible_run(c)), None)
    if selected is None:
        selected = fallback

    cache[key] = selected
    return selected


def _in_selected_inline_branch(context: Any) -> bool:
    """True when an inline run lies in the selected branch of every enclosing inline alternate."""
    branches: list[etree._Element] = []
    branches_in_inline: list[etree._Element] | None = None
    for ancestor in context.context_node.iterancestors():
        tag = ancestor.tag
        if tag in _ALTERNATE_BRANCH_TAGS:
            branches.append(ancestor)
        elif tag == _WP + "inline":
            branches_in_inline = list(branches)
    if not branches_in_inline:
        return True
    cache = context.eval_context
    for branch in branches_in_inline:
        alternate = branch.getparent()
        if alternate is None or alternate.tag != _MC + "AlternateContent":
            continue
        selected = _select_inline_alternate_branch(alternate, cache)
        if selected is not None and branch is not selected:
            return False
    return True


_BOX_XPATH_EXTENSIONS = {
    (None, "in-selected-box-branch"): _in_selected_box_branch,
    (None, "in-selected-inline-branch"): _in_selected_inline_branch,
}
_NUMBERING_XPATH = etree.XPath(
    ".//w:numPr[*][in-selected-box-branch()]", namespaces=nsmap, extensions=_BOX_XPATH_EXTENSIONS
)
# The anchor owns text from a paragraph-only inline drawing. If the drawing holds a box
# table, walk all its boxes in order, including sibling captions in a group or canvas.
_BOXES_AT_DEPTH = "descendant::w:txbxContent[count(ancestor::w:txbxContent) = $depth]"
_INLINE_AT_DEPTH = "wp:inline[count(ancestor::w:txbxContent) = $depth]"
_HAS_BOX_TABLE = ".//w:txbxContent/w:tbl"
_ACTIVE_BOX = (
    "[not(ancestor::mc:Fallback)][not(ancestor::w:del | ancestor::w:moveFrom)]"
    "[in-selected-box-branch()]"
)
_FLOATING_BOXES = f"{_BOXES_AT_DEPTH}[not(ancestor::{_INLINE_AT_DEPTH})]{_ACTIVE_BOX}"
_INLINE_TABLE_BOXES = (
    f"descendant::{_INLINE_AT_DEPTH}[$extract_box_tables and {_HAS_BOX_TABLE}]"
    f"/{_BOXES_AT_DEPTH}{_ACTIVE_BOX}"
)
_BOXES_IN_RUN = f"{_FLOATING_BOXES} | {_INLINE_TABLE_BOXES}"
_INLINE_SHAPES = (
    "descendant::wp:inline[ancestor::w:drawing][not(ancestor::w:del | ancestor::w:moveFrom)]"
)
_INLINE_RUNS = "//w:r[not(ancestor::w:del | ancestor::w:moveFrom)][in-selected-inline-branch()]"
_IN_BOX_TABLE_CELL = (
    "ancestor::w:tc[ancestor::w:txbxContent"
    "[count(ancestor::w:txbxContent) = $depth][not(ancestor::mc:Fallback)]]"
)
# A run without a separately emitted box keeps the original first-inline rule. Only a run
# sharing text with a recovered box needs to exclude alternate copies and box-owned inline text
# (direct box paragraphs always, and box-table cells only when box tables are emitted).
_PARAGRAPH_TEXT_XPATH = etree.XPath(
    "w:r | w:hyperlink"
    f" | w:r[not({_BOXES_IN_RUN})]/{_INLINE_SHAPES}[1]{_INLINE_RUNS}"
    f" | w:r[{_BOXES_IN_RUN}]/{_INLINE_SHAPES}[in-selected-box-branch()]"
    f"[not($extract_box_tables and count(ancestor::w:txbxContent) = $depth and {_HAS_BOX_TABLE})]"
    "[not(ancestor::w:r/parent::w:p[parent::w:txbxContent]"
    "/ancestor::w:txbxContent[count(ancestor::w:txbxContent) = $depth]"
    f"[not(ancestor::mc:Fallback)] and not({_IN_BOX_TABLE_CELL}))]"
    f"[not($extract_box_tables and {_IN_BOX_TABLE_CELL})]"
    f"[1]{_INLINE_RUNS}",
    namespaces=_TEXT_BOX_NAMESPACES,
    extensions=_BOX_XPATH_EXTENSIONS,
)
_TEXT_BOXES = f"w:r/{_FLOATING_BOXES} | w:r/{_INLINE_TABLE_BOXES}"
_TEXT_BOXES_XPATH = etree.XPath(
    _TEXT_BOXES, namespaces=_TEXT_BOX_NAMESPACES, extensions=_BOX_XPATH_EXTENSIONS
)
_TEXT_BOX_DEPTH_XPATH = etree.XPath("count(ancestor::w:txbxContent)", namespaces=nsmap)
_EMITS_BOX_TABLES_XPATH = etree.XPath(
    "not(ancestor::w:tc | ancestor::w:hdr | ancestor::w:ftr)", namespaces=nsmap
)


class _ListLabels:
    """Renders the label Word displays for an auto-numbered paragraph, e.g. "1." or "a)".

    Word stores the numbering definition in `numbering.xml` (bound to a paragraph by `w:numPr`,
    directly or through its style chain) and computes each label at render time. This object
    resolves that definition and keeps the running counters, so `.label()` must be called once per
    numbered paragraph, in document order. It never raises; a paragraph whose numbering cannot be
    resolved gets no label.
    """

    def __init__(self, document: Document):
        try:
            self._numbering = document.part.numbering_part.element
        except Exception:
            self._numbering = None
        self._nums: dict[str, Any] = {}
        self._abstracts: dict[str, Any] = {}
        self._abstract_ids_by_style: dict[str, str] = {}
        self._abstract_ids_of_styles: dict[str, str | None] = {}
        if self._numbering is not None:
            for num in self._numbering.findall(qn("w:num")):
                self._nums.setdefault(num.get(qn("w:numId")), num)
            for abstract in self._numbering.findall(qn("w:abstractNum")):
                abstract_id = abstract.get(qn("w:abstractNumId"))
                self._abstracts.setdefault(abstract_id, abstract)
                if style_id := self._val(abstract, "w:styleLink"):
                    self._abstract_ids_by_style.setdefault(style_id, abstract_id)
        self._levels: dict[tuple[str, int], Any | None] = {}
        self._styles: dict[str | None, Any] = {}
        self._document = document
        self._counters: dict[str, list[int | None]] = {}
        self._restarted: set[tuple[str, int]] = set()
        self._style_num_prs: dict[str | None, tuple[str | None, int | None, str | None]] = {}

    def with_new_counters(self) -> _ListLabels:
        """A renderer for a separately numbered part of the document, such as a text box.

        It shares the numbering definitions and the style lookups of this one, but every list in it
        starts anew, and labeling its paragraphs leaves the counters of this one unchanged.
        """
        list_labels = copy.copy(self)
        list_labels._counters = {}
        list_labels._restarted = set()
        return list_labels

    def style_of(self, paragraph: Paragraph) -> Any:
        """The style of `paragraph`, looked up once per style-id.

        Finding the default style of a paragraph with no explicit style scans every style in the
        document, so the result is kept.
        """
        style_ids = paragraph._p.xpath("./w:pPr/w:pStyle/@w:val")
        key = style_ids[0] if style_ids else None
        if key not in self._styles:
            self._styles[key] = paragraph.style
        return self._styles[key]

    def has_style_numbering(self, paragraph: Paragraph) -> bool:
        """True when `paragraph` gets its numbering from its style chain rather than directly."""
        try:
            return self._style_num_pr(paragraph)[0] not in (None, "0")
        except Exception:
            return False

    def label(self, paragraph: Paragraph) -> str:
        """The label for `paragraph`, advancing the list counters; "" when it has none.

        An empty paragraph that only holds a section break is not numbered by Word, so it has no
        label and does not advance the counters.
        """
        if self._numbering is None or self._is_section_break_mark(paragraph):
            return ""
        try:
            return self._render_label(paragraph)
        except Exception:
            logging.warning("Could not resolve list numbering for a paragraph", exc_info=True)
            return ""

    @staticmethod
    def _is_section_break_mark(paragraph: Paragraph) -> bool:
        """True for an empty paragraph that only holds a section break; Word does not number it.

        A paragraph that also holds any text, even inside a content control, or a drawing, object,
        field, break or tab is not empty.
        """
        return bool(paragraph._p.xpath("./w:pPr/w:sectPr")) and not paragraph._p.xpath(
            _CONTENT_XPATH
        )

    def _render_label(self, paragraph: Paragraph) -> str:
        num_id, ilvl, style_id = self._resolve_num_pr(paragraph)
        if num_id in (None, "0"):
            return ""
        num = self._nums.get(num_id)
        if num is None:
            return ""
        abstract_id = self._resolve_abstract_id(num)
        abstract = self._abstracts.get(abstract_id)
        if abstract is None:
            return ""

        if ilvl is None:
            linked = (
                self._xpath(abstract, f'./w:lvl[w:pStyle/@w:val="{style_id}"]/@w:ilvl')
                if style_id is not None
                else []
            )
            ilvl = int(linked[0]) if linked else 0
        if not 0 <= ilvl <= _MAX_LIST_LEVEL:
            return ""
        lvl = self._level(num, abstract, ilvl)
        if lvl is None:
            return ""

        counters = self._counters.setdefault(abstract_id, [None] * (_MAX_LIST_LEVEL + 1))
        has_override = bool(num.xpath(f'./w:lvlOverride[@w:ilvl="{ilvl}"]/w:startOverride'))
        if has_override and (num_id, ilvl) not in self._restarted:
            self._restarted.add((num_id, ilvl))
            counters[ilvl] = self._level_start(num, lvl, ilvl)
        elif counters[ilvl] is None:
            counters[ilvl] = self._level_start(num, lvl, ilvl)
        else:
            counters[ilvl] += 1
        for deeper in range(ilvl + 1, _MAX_LIST_LEVEL + 1):
            deeper_lvl = self._level(num, abstract, deeper)
            restart = None if deeper_lvl is None else self._val(deeper_lvl, "w:lvlRestart")
            if restart is None or (restart != "0" and ilvl < int(restart)):
                counters[deeper] = None

        if self._val(lvl, "w:numFmt") in ("bullet", "none"):
            return ""

        # -- "legal" numbering shows every number in this label as decimal: "Section 1.01" below
        # -- "Article I". Word keeps the leading zero of a level that has one. --
        legal = lvl.find(qn("w:isLgl"))
        is_legal = legal is not None and legal.get(qn("w:val")) not in _OFF_VALUES

        def render_placeholder(match: re.Match[str]) -> str:
            level = int(match.group(1)) - 1
            if level > ilvl:
                return ""
            referenced = self._level(num, abstract, level)
            if referenced is None:
                return ""
            count = counters[level]
            num_fmt = self._val(referenced, "w:numFmt") or "decimal"
            if is_legal and num_fmt not in ("decimalZero", "bullet", "none"):
                num_fmt = "decimal"
            return self._format_number(
                self._level_start(num, referenced, level) if count is None else count, num_fmt
            )

        try:
            return re.sub(r"%(\d)", render_placeholder, self._val(lvl, "w:lvlText") or "").strip()
        except _UnrenderableLabel:
            return ""

    def _resolve_abstract_id(self, num: Any) -> str | None:
        """The id of the abstract definition that holds the levels of `num`.

        Word gives a list that uses a list style an abstract definition with no levels, only a
        `w:numStyleLink` naming the style. The levels are in the abstract definition the style
        points to, and the list shares its counters. When the style does not lead to one, it is the
        definition that names the same style in its `w:styleLink`.
        """
        abstract_id = self._val(num, "w:abstractNumId")
        abstract = self._abstracts.get(abstract_id)
        style_id = None if abstract is None else self._val(abstract, "w:numStyleLink")
        if style_id is None:
            return abstract_id
        if style_id not in self._abstract_ids_of_styles:
            self._abstract_ids_of_styles[style_id] = self._abstract_id_of_style(style_id)
        return self._abstract_ids_of_styles[style_id] or abstract_id

    def _abstract_id_of_style(self, style_id: str) -> str | None:
        """The id of the abstract definition with the levels of list style `style_id`, if any."""
        style = self._document.styles.element.get_by_id(style_id)
        num_prs = [] if style is None else style.xpath("./w:pPr/w:numPr")
        num = self._nums.get(self._num_pr_values(num_prs)[0])
        abstract_id = None if num is None else self._val(num, "w:abstractNumId")
        abstract = self._abstracts.get(abstract_id)
        if abstract is not None and self._val(abstract, "w:numStyleLink") is None:
            return abstract_id
        return self._abstract_ids_by_style.get(style_id)

    def _resolve_num_pr(self, paragraph: Paragraph) -> tuple[str | None, int | None, str | None]:
        """The `(numId, ilvl, style_id)` in effect for `paragraph`, `None` for any not specified.

        The paragraph's own `w:numPr` takes precedence over that of its style chain. `style_id` is
        the style that supplied the `numId`.
        """
        own_num_id, own_ilvl = self._num_pr_values(paragraph._p.xpath("./w:pPr/w:numPr"))
        style_num_id, style_ilvl, style_id = self._style_num_pr(paragraph)
        num_id = own_num_id if own_num_id is not None else style_num_id
        ilvl = own_ilvl if own_ilvl is not None else style_ilvl
        return num_id, ilvl, style_id if own_num_id is None else None

    def _style_num_pr(self, paragraph: Paragraph) -> tuple[str | None, int | None, str | None]:
        """The `(numId, ilvl, style_id)` the paragraph's style chain (`basedOn`) provides.

        This depends only on the paragraph's style-id, so it is resolved once per style-id. See
        `_DocxPartitioner._style_name()` for why `Paragraph.style` is worth avoiding.
        """
        paragraph_style_id = paragraph._p.style
        if paragraph_style_id not in self._style_num_prs:
            self._style_num_prs[paragraph_style_id] = self._resolve_style_num_pr(paragraph)
        return self._style_num_prs[paragraph_style_id]

    def _resolve_style_num_pr(
        self, paragraph: Paragraph
    ) -> tuple[str | None, int | None, str | None]:
        num_id: str | None = None
        ilvl: int | None = None
        style_id: str | None = None
        style = self.style_of(paragraph)
        seen: set[str] = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            style_num_id, style_ilvl = self._num_pr_values(style.element.xpath("./w:pPr/w:numPr"))
            if num_id is None and style_num_id is not None:
                num_id, style_id = style_num_id, style.style_id
            if ilvl is None:
                ilvl = style_ilvl
            style = getattr(style, "base_style", None)
        return num_id, ilvl, style_id

    def _num_pr_values(self, num_prs: list[Any]) -> tuple[str | None, int | None]:
        """The `(numId, ilvl)` of the first `w:numPr` in `num_prs`, `None` for any absent."""
        if not num_prs:
            return None, None
        ilvl = self._val(num_prs[0], "w:ilvl")
        return self._val(num_prs[0], "w:numId"), None if ilvl is None else int(float(ilvl))

    @staticmethod
    def _val(element: Any, child_tag: str) -> str | None:
        """The `w:val` attribute of the `child_tag` child of `element`, None when absent."""
        child = element.find(qn(child_tag))
        return None if child is None else child.get(qn("w:val"))

    def _level(self, num: Any, abstract: Any, ilvl: int) -> Any | None:
        """The `w:lvl` definition in effect for `ilvl` of `num`, None when undefined."""
        key = (num.get(qn("w:numId")), ilvl)
        if key not in self._levels:
            found = num.xpath(f'./w:lvlOverride[@w:ilvl="{ilvl}"]/w:lvl') or self._xpath(
                abstract, f'./w:lvl[@w:ilvl="{ilvl}"]'
            )
            self._levels[key] = found[0] if found else None
        return self._levels[key]

    @staticmethod
    def _xpath(element: Any, expression: str) -> list[Any]:
        """Evaluate `expression` on `element`, which may be a plain lxml element."""
        return etree.XPath(expression, namespaces=nsmap)(element)

    def _level_start(self, num: Any, lvl: Any, ilvl: int) -> int:
        """The value level `ilvl` of `num` starts, or restarts, at."""
        override = num.xpath(f'./w:lvlOverride[@w:ilvl="{ilvl}"]/w:startOverride/@w:val')
        return int(override[0]) if override else self._start(lvl)

    def _start(self, lvl: Any) -> int:
        start = self._val(lvl, "w:start")
        return 1 if start is None else int(start)

    @staticmethod
    def _format_number(value: int, num_fmt: str) -> str:
        """`value` rendered in the Word number format `num_fmt`.

        Raises `_UnrenderableLabel` for a format or value this cannot render as Word does.
        """
        if not 0 <= value <= _MAX_LIST_NUMBER:
            raise _UnrenderableLabel
        if num_fmt == "decimal":
            return str(value)
        if num_fmt == "decimalZero":
            return f"{value:02d}"
        if num_fmt in ("lowerLetter", "upperLetter") and value > 0:
            letters = chr(ord("a") + (value - 1) % 26) * ((value - 1) // 26 + 1)
            return letters if num_fmt == "lowerLetter" else letters.upper()
        if num_fmt in _ARABIC_LETTERS and value > 0:
            # -- Word also puts an invisible U+200C beside each letter, left out here --
            letters = _ARABIC_LETTERS[num_fmt]
            return letters[(value - 1) % 28] * ((value - 1) // 28 + 1)
        if num_fmt in _KOREAN_LETTERS and value > 0:
            # -- after the 14th letter the standard repeats letters, but Word starts over --
            return _KOREAN_LETTERS[num_fmt][(value - 1) % 14]
        if num_fmt in _EAST_ASIAN_DIGITS:
            return "".join(_EAST_ASIAN_DIGITS[num_fmt][int(digit)] for digit in str(value))
        if num_fmt in _EAST_ASIAN_SEQUENCES:
            sequence = _EAST_ASIAN_SEQUENCES[num_fmt]
            return sequence[value - 1] if 1 <= value <= len(sequence) else str(value)
        if num_fmt in _EAST_ASIAN_COUNTING:
            return _east_asian_counting_number(value, num_fmt)
        if num_fmt in ("lowerRoman", "upperRoman") and 0 < value < 4000:
            roman = ""
            for numeral, size in _ROMAN_NUMERALS:
                count, value = divmod(value, size)
                roman += numeral * count
            return roman.lower() if num_fmt == "lowerRoman" else roman
        if num_fmt == "ordinal":
            suffix = (
                "th"
                if 10 <= value % 100 <= 20
                else {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
            )
            return f"{value}{suffix}"
        if num_fmt == "decimalEnclosedCircle":
            return chr(0x2460 + value - 1) if 1 <= value <= 20 else str(value)
        raise _UnrenderableLabel


def _east_asian_counting_number(value: int, num_fmt: str) -> str:
    """`value` written with units, like 二十一 for 21, as Word does for `num_fmt`."""
    if num_fmt == "chineseCounting" and (value == 0 or value >= 100):
        return "".join("○一二三四五六七八九"[int(digit)] for digit in str(value))
    if num_fmt == "koreanLegal" and 0 < value < 100:
        return _KOREAN_NATIVE_TENS[value // 10] + _KOREAN_NATIVE_ONES[value % 10]

    digits, units, zero = _EAST_ASIAN_COUNTING[num_fmt]
    if value == 0 and zero:
        return zero
    # -- no source shows how Word writes a Korean number from 10,000 on, or zero --
    if value == 0 or value >= 10 ** len(units):
        raise _UnrenderableLabel

    is_chinese = num_fmt.startswith("chinese")
    text, skipped_zero = "", False
    for power in reversed(range(len(units))):
        digit = value // 10**power % 10
        if digit == 0:
            skipped_zero = text != ""
            continue
        # -- Chinese writes one zero for each gap inside a number, like 一百〇一 for 101 --
        if skipped_zero and is_chinese:
            text += zero
        skipped_zero = False
        # -- Japanese and Korean leave out the 1 of 10, 100 and 1,000, but not in 一万一千 --
        is_one_implied = digit == 1 and power in (1, 2, 3) and not (power == 3 and text)
        text += ("" if is_one_implied and not is_chinese else digits[digit - 1]) + units[power]

    # -- 10 to 19 are 十 to 十九, except in legal numbers --
    return text[1:] if num_fmt != "chineseLegalSimplified" and text.startswith("一十") else text


class _UnrenderableLabel(Exception):
    """A list label whose number format or value cannot be rendered the way Word does."""


_MAX_LIST_LEVEL = 8
_MAX_LIST_NUMBER = 32767

# -- the letters of Arabic lists, in alphabetical order and in the older abjad order --
_ARABIC_LETTERS = {
    "arabicAlpha": "أبتثجحخدذرزسشصضطظعغفقكلمنهوي",
    "arabicAbjad": "أبجدهوزحطيكلمنسعفصقرشتثخذضظغ",
}

# -- the 14 basic Korean consonants, with the vowel "a" (ganada) and on their own (chosung) --
_KOREAN_LETTERS = {
    "ganada": "가나다라마바사아자차카타파하",
    "chosung": "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ",
}

# -- formats that write a number digit by digit, with their digits 0 to 9 --
_EAST_ASIAN_DIGITS = {
    "decimalFullWidth": "０１２３４５６７８９",
    "ideographDigital": "〇一二三四五六七八九",
    "koreanDigital": "영일이삼사오육칠팔구",
    "koreanDigital2": "零一二三四五六七八九",
}

# -- formats that go on with the number 11 or 13 after their last character. The eleventh zodiac
# -- sign is 戍 (U+620D) as Word shows it, not the standard 戌 (U+620C). --
_EAST_ASIAN_SEQUENCES = {
    "ideographTraditional": "甲乙丙丁戊己庚辛壬癸",
    "ideographZodiac": "子丑寅卯辰巳午未申酉戍亥",
}

# -- formats that write a number with units: the digits 1 to 9, the units of 1, 10, 100 and so on,
# -- and zero --
_EAST_ASIAN_COUNTING = {
    "chineseCounting": ("一二三四五六七八九", ("", "十"), "○"),
    "chineseCountingThousand": ("一二三四五六七八九", ("", "十", "百", "千", "万"), "〇"),
    "chineseLegalSimplified": ("壹贰叁肆伍陆柒捌玖", ("", "拾", "佰", "仟", "萬"), "零"),
    "japaneseCounting": ("一二三四五六七八九", ("", "十", "百", "千", "万"), "〇"),
    "koreanCounting": ("일이삼사오육칠팔구", ("", "십", "백", "천"), ""),
    "koreanLegal": ("일이삼사오육칠팔구", ("", "십", "백", "천"), ""),
}
_KOREAN_NATIVE_TENS = ("", "열", "스물", "서른", "마흔", "쉰", "예순", "일흔", "여든", "아흔")
_KOREAN_NATIVE_ONES = ("", "하나", "둘", "셋", "넷", "다섯", "여섯", "일곱", "여덟", "아홉")

_ROMAN_NUMERALS = (
    ("M", 1000),
    ("CM", 900),
    ("D", 500),
    ("CD", 400),
    ("C", 100),
    ("XC", 90),
    ("L", 50),
    ("XL", 40),
    ("X", 10),
    ("IX", 9),
    ("V", 5),
    ("IV", 4),
    ("I", 1),
)


class _NullPicturePartitioner:
    """Skip pictures by default, or emit their authored alt text when explicitly requested."""

    @classmethod
    def iter_elements(cls, paragraph: Paragraph, opts: DocxPartitionerOptions) -> Iterator[Image]:
        """Generate alt-text Image elements without opening image data or performing OCR."""
        if not opts.include_image_alt_text:
            return
        for properties in paragraph._p.xpath(
            ".//w:drawing/*[self::wp:inline or self::wp:anchor]"
            "[a:graphic/a:graphicData/pic:pic]/wp:docPr"
        ):
            if any(a.tag in (qn("w:del"), qn("w:moveFrom")) for a in properties.iterancestors()):
                continue
            if next(properties.iterancestors(_MC + "Fallback"), None) is not None:
                continue
            parts = [properties.get(attr, "").strip() for attr in ("title", "descr")]
            text = "\n".join(dict.fromkeys(part for part in parts if part))
            if text:
                yield Image(
                    text,
                    detection_origin=DETECTION_ORIGIN,
                    metadata=ElementMetadata(
                        filename=opts.metadata_file_path,
                        last_modified=opts.last_modified,
                        page_number=opts.metadata_page_number,
                    ),
                )


def _table_page_breaks(tbl: CT_Tbl, follows_split_row: bool = False) -> tuple[bool, int, bool]:
    """(starts_new_page, page_break_count, ends_with_split_row) for `tbl`.

    `page_break_count` is the number of pages that start after the first content of the table.

    Word writes a `w:lastRenderedPageBreak` where text is on another page than the text before it,
    which in a table is not always a new page. The cells of a row are side by side, so when a row is
    split across pages, each cell can have a break for the same new page, and the next cell starts
    with a break because its text is back on the page the row started on. The text right after a
    split row starts with a break too, even on the page the row ended on.

    So only the first cell of a row says whether the row starts a new page, unless it follows a
    split row, and the cell with the most breaks inside it says how many pages the row goes on for.
    """
    starts_new_page, page_break_count = False, 0
    for row_idx, tr in enumerate(tbl.tr_lst):
        cells = [_cell_page_breaks(tc) for tc in tr.tc_lst]
        if cells and cells[0][0] and not follows_split_row:
            if row_idx == 0:
                starts_new_page = True
            else:
                page_break_count += 1
        row_page_break_count = max((count for _, count in cells), default=0)
        page_break_count += row_page_break_count
        follows_split_row = row_page_break_count > 0
    return starts_new_page, page_break_count, follows_split_row


def _cell_page_breaks(tc: CT_Tc) -> tuple[bool, int]:
    """(starts_with_page_break, count of rendered page-breaks after the first content) for `tc`."""
    starts_with_page_break, page_break_count = False, 0
    has_content = follows_split_row = False
    for block in tc.iterchildren(qn("w:p"), qn("w:tbl")):
        if isinstance(block, CT_Tbl):
            starts_new_page, count, follows_split_row = _table_page_breaks(block, follows_split_row)
            if starts_new_page and has_content:
                page_break_count += 1
            elif starts_new_page:
                starts_with_page_break = True
            page_break_count += count
            has_content = True
            continue
        for item in _run_content(block):
            if item.tag != qn("w:lastRenderedPageBreak"):
                has_content = True
            elif not has_content:
                starts_with_page_break = True
            elif not follows_split_row:
                page_break_count += 1
            follows_split_row = False
        follows_split_row = False
    return starts_with_page_break, page_break_count


def _starts_with_page_break(p: CT_P) -> bool:
    """True when a rendered page-break comes before all other content in `p`.

    The position of the break in the fragments python-docx splits a paragraph into does not tell,
    because an empty run, or the whole of a hyperlink that starts with the break, is a fragment
    before it.
    """
    first_item = next(iter(_run_content(p)), None)
    return first_item is not None and first_item.tag == qn("w:lastRenderedPageBreak")


def _run_content(p: CT_P) -> list[BaseOxmlElement]:
    """The content of each run in `p`, including those in a hyperlink, in document order.

    Leaves out what renders nothing: run properties, empty text, and the characters and instruction
    of a field.
    """
    return p.xpath(
        "(./w:r | ./w:hyperlink/w:r)/*[not(self::w:rPr) and not(self::w:t[not(node())])"
        " and not(self::w:fldChar) and not(self::w:instrText)]"
    )
