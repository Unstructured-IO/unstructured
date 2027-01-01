"""Partitioner for Excel 2007+ (XLSX) spreadsheets."""

from __future__ import annotations

import datetime as dt
import heapq
import io
import math
import posixpath
import re
import struct
import sys
import warnings
import zipfile
import zlib
from array import array
from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property
from itertools import zip_longest
from operator import itemgetter
from typing import IO, Any, Callable, Iterator, Optional, Sequence
from xml.parsers import expat

import numpy as np
import openpyxl
import pandas as pd
import xlrd
from lxml import etree
from msoffcrypto import OfficeFile
from msoffcrypto.exceptions import FileFormatError
from openpyxl.cell.cell import TYPE_ERROR
from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.packaging.relationship import get_rels_path
from openpyxl.xml.functions import fromstring
from pandas.io.excel._openpyxl import OpenpyxlReader
from pandas.io.excel._xlrd import XlrdReader
from pandas.io.formats.format import DataFrameFormatter
from pandas.io.formats.html import HTMLFormatter
from pandas.io.formats.printing import pprint_thing
from typing_extensions import Self, TypeAlias

from unstructured.chunking import add_chunking_strategy
from unstructured.cleaners.core import clean_bullets
from unstructured.common.html_table import HtmlTable
from unstructured.documents.elements import (
    Element,
    ElementMetadata,
    ListItem,
    NarrativeText,
    Table,
    Text,
    Title,
)
from unstructured.errors import UnprocessableEntityError
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.text_type import (
    is_bulleted_text,
    is_possible_narrative_text,
    is_possible_numbered_list,
    is_possible_title,
)
from unstructured.partition.utils.config import env_config
from unstructured.telemetry import partition_runtime_telemetry

_CellCoordinate: TypeAlias = "tuple[int, int]"

DETECTION_ORIGIN: str = "xlsx"

_ZIP_SIGNATURE = b"PK\x03\x04"
_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


@partition_runtime_telemetry("xlsx")
@apply_metadata(FileType.XLSX)
@add_chunking_strategy
def partition_xlsx(
    filename: Optional[str] = None,
    *,
    file: Optional[IO[bytes]] = None,
    find_subtable: bool = True,
    include_header: bool = False,
    include_hidden_sheets: bool = True,
    infer_table_structure: bool = True,
    starting_page_number: int = 1,
    include_cell_errors: bool = False,
    include_drawing_text: bool = True,
    **kwargs: Any,
) -> list[Element]:
    """Partitions Microsoft Excel Documents in .xlsx format into its document elements.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    find_subtable
        Detect "subtables" on each worksheet and partition each of those as a separate `Table`
        element. When `False`, each worksheet is partitioned as a single `Table` element. A
        subtable is a contiguous block of cells with more than two cells in each row.
    infer_table_structure
        If True, any Table elements that are extracted will also have a metadata field
        named "text_as_html" where the table's text content is rendered into an html string.
        I.e., rows and cells are preserved.
        Whether True or False, the "text" field is always present in any Table element
        and is the text content of the table (no structure).
    include_header
        Determines whether or not header info is included in text and medatada.text_as_html
    include_hidden_sheets
        Include hidden and very-hidden worksheets by default. When False, skip parsing
        them into data frames. Page numbers still refer to the original workbook order.
    include_cell_errors
        If True, preserve XLSX error values such as #DIV/0! and #N/A as visible text. By default
        retain the reader's missing-cell treatment. This option does not calculate formulas.
    include_drawing_text
        If True, include the text of the text boxes and shapes on each XLSX worksheet. The text
        comes after the block of cells that its drawing starts beside or below, as `Text`, or
        `ListItem` for a paragraph with its own bullet or number. Hidden shapes are read, like
        hidden cells. Charts, SmartArt, equations and cell comments are not read, and XLS workbooks
        give no drawing text. A warning tells when a broken drawing is skipped, or when text is cut
        off because the drawings of the workbook have more than 5 MB of XML or 10,000 paragraphs.

    Notes
    -----
    The shared XLSX/XLS reader preserves literal text such as "NA", "N/A", "None", and "null".
    Empty cells and empty strings remain missing. Unless include_cell_errors is enabled, Excel
    error cells retain the engine's existing behavior. Formula caches are not recalculated.
    Numeric and boolean cells retain their values when a column
    also contains blanks or text. Excel display formats such as currencies are not applied. An
    XLSX date is written as "2026-01-02", without a time, when its format shows only the date.
    """
    opts = _XlsxPartitionerOptions(
        file_path=filename,
        file=file,
        find_subtable=find_subtable,
        include_header=include_header,
        include_hidden_sheets=include_hidden_sheets,
        infer_table_structure=infer_table_structure,
        include_cell_errors=include_cell_errors,
    )

    elements: list[Element] = []
    with open_excel_workbook(
        opts._file_bytes,
        compact_empty_rows=opts.find_subtable,
        for_display=True,
        preserve_error_cells=opts._include_cell_errors,
    ) as reader:
        drawing_reader = _DrawingReader(reader) if include_drawing_text else None
        for page_number, sheet_name in enumerate(reader.sheet_names, start=starting_page_number):
            if not include_hidden_sheets and reader.is_sheet_hidden(sheet_name):
                continue
            # The exhausted generator releases the frame and subtable views before the drawings of
            # this sheet are read and the next sheet is parsed. Keeping them in this loop would
            # retain them during those reads.
            cells = list(
                _partition_sheet(
                    reader.parse(sheet_name, header=opts.header_row_idx),
                    sheet_name,
                    page_number,
                    opts,
                    reader.worksheet_rows,
                )
            )
            drawings = (
                (
                    row,
                    element_type(text=text, metadata=_get_metadata(sheet_name, page_number, opts)),
                )
                for row, element_type, text in (
                    drawing_reader.read(sheet_name) if drawing_reader else []
                )
            )
            # -- in reading order, where a note beside a table comes after that table --
            merged = heapq.merge(cells, drawings, key=itemgetter(0))
            elements.extend(element for _, element in merged)
        if drawing_reader:
            drawing_reader.log_missing_text()

    return elements


def _partition_sheet(
    sheet: pd.DataFrame,
    sheet_name: str,
    page_number: int,
    opts: _XlsxPartitionerOptions,
    worksheet_rows: Sequence[int],
) -> Iterator[tuple[int, Element]]:
    """Partition one worksheet without retaining its frame while the next sheet is read.

    Each element comes with the worksheet row it starts in, counted from 0.
    """
    # Header-only sheets have no populated data cells for component detection.
    check_header = opts.find_subtable and opts.include_header
    header_only = check_header and sheet.empty and len(sheet.columns) > 0
    header_columns: set[int] = set()
    header_row = worksheet_rows[0] if worksheet_rows else 0
    if check_header:
        header_columns = {
            i
            for i, name in enumerate(sheet.columns)
            if pd.notna(name) and str(name).strip() and name != f"Unnamed: {i}"
        }
        first = min(header_columns, default=len(sheet.columns))
        if header_only:
            if first == len(sheet.columns):
                return
            sheet = sheet.iloc[:, first:]
        elif first == len(sheet.columns) - 1 and sheet.iloc[:, :first].isna().all(axis=None):
            # Single-column components emit text rows with no table to render the heading.
            heading = Text(
                text=str(sheet.columns[first]),
                metadata=_get_metadata(sheet_name, page_number, opts),
            )
            yield header_row, heading
    if not opts.find_subtable or header_only:
        text, html = _render_table(sheet, opts)
        if not text or (header_only and not text.strip()):
            return
        metadata = _get_metadata(sheet_name, page_number, opts)
        metadata.text_as_html = html
        yield 0, Table(text=text, metadata=metadata)
        return

    components = _ConnectedComponents.from_worksheet_df(sheet)
    for component_idx, component in enumerate(components):
        subtable = component.subtable_with_headers(header_columns)
        subtable_parser = _SubtableParser(subtable)
        # -- the data-frame lacks the header row and most empty rows. A subtable has no empty rows,
        # -- so its rows are adjacent in the worksheet too.
        row = worksheet_rows[component.min_x + (1 if opts.include_header else 0)]
        # -- the first table shows the header row when one of its own columns has a heading, so the
        # -- block starts there, even with empty rows or text rows above the table --
        shows_header = (
            component_idx == 0
            and subtable_parser.core_table is not None
            and not header_columns.isdisjoint(component.columns_with_headers(header_columns))
        )

        # -- The data rows of a block without a core-table are emitted as text. Render its headings
        # -- first if it adds a heading that no table on the sheet shows. --
        added_columns = component.added_heading_columns(header_columns)
        if (
            added_columns
            and subtable_parser.core_table is None
            and not added_columns.issubset(components.table_columns(header_columns))
        ):
            text, html = _render_table(subtable.iloc[:0], opts)
            metadata = _get_metadata(sheet_name, page_number, opts)
            metadata.text_as_html = html
            # -- only the block directly below the header row adds a heading, so this is first --
            yield header_row, Table(text=text, metadata=metadata)

        # -- emit each leading single-cell row as its own `Text`-subtype element --
        for content in subtable_parser.iter_leading_single_cell_rows_texts():
            element = _create_element(str(content))
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            yield header_row if shows_header else row, element
            row += 1

        core_table = subtable_parser.core_table
        if core_table is not None:
            text, html = _render_table(core_table, opts)
            element = Table(text=text)
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            element.metadata.text_as_html = html
            yield header_row if shows_header else row, element
            row += len(core_table)

        # -- no core-table is emitted if it's empty (all rows are single-cell rows) --
        for content in subtable_parser.iter_trailing_single_cell_rows_texts():
            element = _create_element(str(content))
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            yield row, element
            row += 1


class _TableRowRenderer(HTMLFormatter):
    """Apply Pandas' column formatting while retaining only one row of HTML at a time."""

    def __init__(self, frame: pd.DataFrame, *, header: bool, include_html: bool):
        # -- by default Pandas writes a line break or tab in a text cell as its escape sequence,
        # -- so "a<LF>b" becomes the literal text `a\nb`. Format object columns without that
        # -- escaping; HTML escaping and every other column's formatting are unchanged. --
        formatters = [
            _format_text_cell if pd.api.types.is_object_dtype(dtype) else None
            for dtype in frame.dtypes
        ]
        super().__init__(
            DataFrameFormatter(
                frame,
                index=False,
                header=header,
                na_rep="",
                formatters=formatters,  # pyright: ignore[reportArgumentType]
            )
        )
        self._html = io.StringIO() if include_html else None
        self._text = io.StringIO()

    def _get_formatted_values(self) -> dict[int, list[str]]:
        # -- Pandas writes a missing date or duration as "NaT" whatever `na_rep` says. Leave it
        # -- empty like any other missing cell, so a blank date cell stays blank. --
        values = super()._get_formatted_values()
        frame = self.fmt.tr_frame
        for i, column_values in values.items():
            column = frame.iloc[:, i]
            if column.dtype.kind in "mM":
                missing = column.isna().tolist()
                values[i] = ["" if na else value for value, na in zip(column_values, missing)]
        return values

    def write_tr(self, *args: Any, **kwargs: Any) -> None:
        self.elements.clear()
        super().write_tr(*args, **kwargs)
        table = HtmlTable.from_html_text("<table>" + "\n".join(self.elements) + "</table>")
        self.elements.clear()
        if self._html is not None:
            self._html.write(table.html[len("<table>") : -len("</table>")])
        if table.text:
            if self._text.tell():
                self._text.write("\n\n")
            self._text.write(table.text)

    def table_text_and_html(self) -> tuple[str, str | None]:
        self.render()
        html = None
        if self._html is not None:
            html = "<table>" + self._html.getvalue() + "</table>"
        return self._text.getvalue(), html


def _render_table(frame: pd.DataFrame, opts: _XlsxPartitionerOptions) -> tuple[str, str | None]:
    """Render normalized text and optional HTML without a worksheet-sized HTML tree."""
    return _TableRowRenderer(
        frame, header=opts.include_header, include_html=opts.infer_table_structure
    ).table_text_and_html()


def _format_text_cell(value: Any) -> str:
    """Pandas' default cell formatting, without escaping a line break or tab in the text."""
    return pprint_thing(value)


def _cell_for_display(value: Any) -> Any:
    """Protect booleans and fractional numbers before Pandas can coerce the column."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        # -- the engines return whole numbers as ints and Excel errors as NaN. Treat errors
        # like empty cells so they cannot promote an otherwise integer column to floats. --
        return "" if math.isnan(value) else str(value)
    return value


# -- the parts of a number format that are not date or time codes: quoted text, a locale, color or
# -- elapsed time in brackets, and a character that is escaped, skipped or repeated --
_FORMAT_LITERAL_RE = re.compile(r'"[^"]*"|\[[^\]]*\]|[\\_*].')
# -- a section used only for some values, like "[<1]" --
_FORMAT_CONDITION_RE = re.compile(r"\[[<>=]")

# -- the most characters Excel allows in a number format. openpyxl reads a longer one from the file,
# -- and matching many unclosed brackets takes quadratic time --
_NUMBER_FORMAT_MAX_CHARS = 255


def _is_date_only_format(number_format: str) -> bool:
    """Whether a cell with this Excel number format shows the date of its value and no time.

    A format longer than Excel allows is not parsed, so its cells keep their time. So do those of a
    format with a condition, like "[<1]", where the value decides which section is shown.
    """
    if len(number_format) > _NUMBER_FORMAT_MAX_CHARS or _FORMAT_CONDITION_RE.search(number_format):
        return False
    codes = _FORMAT_LITERAL_RE.sub("", number_format).partition(";")[0].lower()
    return any(c in codes for c in "dy") and not any(c in codes for c in "hs")


class ExcelWorkbookReader:
    """A validated workbook supporting worksheet-at-a-time reads."""

    def __init__(self, reader: Any, *, for_display: bool = False):
        self._reader = reader
        self._for_display = for_display

    @property
    def sheet_names(self) -> list[str]:
        """Worksheet titles in workbook order."""
        return self._reader.sheet_names

    @property
    def worksheet_rows(self) -> Sequence[int]:
        """The worksheet row, from 0, of each row of the last worksheet read, header included."""
        return getattr(self._reader, "kept_rows", range(sys.maxsize))

    def parse(self, sheet_name: str, *, header: int | None = None) -> pd.DataFrame:
        """Read one worksheet, optionally preserving individual cell values for table output."""
        frame = self._reader.parse(
            sheet_name=sheet_name,
            header=header,
            keep_default_na=False,
            na_values=[""],
            # Pandas uses the default factory for each column without an explicit converter.
            converters=defaultdict(lambda: _cell_for_display) if self._for_display else None,
        )
        if self._for_display and header == 0:
            self._restore_repeated_header_labels(frame, sheet_name)
        return frame

    def _restore_repeated_header_labels(self, frame: pd.DataFrame, sheet_name: str) -> None:
        """Give `frame` the labels the header row holds where Pandas has renamed a repeated one.

        Pandas makes a repeated label unique as it reads the header row, writing "name.1" for a
        second "name". An empty header cell keeps the "Unnamed: n" label Pandas gives it.
        """
        # -- `na_filter=False` keeps an empty cell as "", distinct from an Excel error's NaN --
        top = self._reader.parse(
            sheet_name=sheet_name, header=None, nrows=1, dtype=object, na_filter=False
        )
        cells = top.iloc[0].tolist() if len(top) else []
        labels = [cell for cell in cells if cell != ""]
        if len(labels) == len(set(labels)):
            return
        # -- `object` keeps each label as read; Pandas would otherwise make 2 "2.0" beside a 1.5 --
        frame.columns = pd.Index(
            [
                label if cell == "" else cell
                for cell, label in zip_longest(cells, frame.columns, fillvalue="")
            ],
            dtype=object,
        )

    def is_sheet_hidden(self, sheet_name: str) -> bool:
        """Whether XLSX/XLS marks the worksheet hidden or very hidden."""
        book = self._reader.book
        if isinstance(book, xlrd.book.Book):
            return book.sheet_by_name(sheet_name).visibility != 0
        return book[sheet_name].sheet_state != "visible"


@contextmanager
def open_excel_workbook(
    file_bytes: bytes,
    *,
    compact_empty_rows: bool = False,
    for_display: bool = False,
    preserve_error_cells: bool = False,
) -> Iterator[ExcelWorkbookReader]:
    """Open a workbook after rejecting password-protected files and validating its cell count.

    The returned Pandas reader supports reading individual sheets in workbook order. Callers
    should release each data-frame before parsing the next sheet. Empty-row compaction is safe
    for subtable detection, but must be disabled when sheet row coordinates are significant.
    Display mode preserves individual numeric values for rendering. The default keeps typed
    columns for other consumers. The reader closes even if parsing or processing a sheet fails.
    When preserve_error_cells is enabled, XLSX error cells retain their displayed error text.
    """
    _reject_encrypted_workbook(file_bytes)
    if file_bytes.startswith(_ZIP_SIGNATURE):
        engine = "openpyxl"
    elif file_bytes.startswith(_OLE_SIGNATURE):
        engine = "xlrd"
    else:
        raise UnprocessableEntityError("Not a valid XLSX or XLS file.")
    compact_empty_rows = compact_empty_rows and engine == "openpyxl"
    max_cells = env_config.XLSX_MAX_CELLS
    try:
        _check_worksheet_cell_count(file_bytes, engine, max_cells, compact_empty_rows)
    except (IndexError, TypeError, ValueError):
        # -- openpyxl raises one of these when it cannot read the cell styles. When the cause is
        # -- something else, the second attempt raises the same error.
        if engine != "openpyxl":
            raise
        file_bytes = _keep_only_number_formats(file_bytes)
        _check_worksheet_cell_count(file_bytes, engine, max_cells, compact_empty_rows)
    stream = io.BytesIO(file_bytes)
    if engine == "openpyxl" and (compact_empty_rows or for_display or preserve_error_cells):
        reader = _RowCompactingOpenpyxlReader(
            stream,
            compact_empty_rows=compact_empty_rows,
            for_display=for_display,
            preserve_error_cells=preserve_error_cells,
        )
    elif for_display:
        reader = _DisplayXlrdReader(stream)
    else:
        reader = pd.ExcelFile(stream, engine=engine)
    try:
        yield ExcelWorkbookReader(reader, for_display=for_display)
    finally:
        reader.close()


_STYLES_PART = "xl/styles.xml"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

# -- the styles openpyxl needs to define its default "Normal" style --
_DEFAULT_STYLES = f"""\
<styleSheet xmlns="{_SHEET_NS}">
  <fonts><font/></fonts>
  <fills><fill><patternFill/></fill></fills>
  <borders><border/></borders>
  <cellStyleXfs><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellStyles><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _keep_only_number_formats(file_bytes: bytes) -> bytes:
    """The XLSX file `file_bytes` without fonts, fills, borders and named styles.

    Some programs write styles that other spreadsheet applications accept but openpyxl does not,
    such as an empty `<fill/>`, and openpyxl then cannot load the workbook at all. Only the number
    format of each cell is needed here, to tell a date from a number.
    """
    buffer = io.BytesIO(file_bytes)
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as archive:
        if _STYLES_PART not in archive.namelist():
            return file_bytes
        parser = etree.XMLParser(resolve_entities=False)
        original = etree.fromstring(archive.read(_STYLES_PART), parser)
        styles = etree.fromstring(_DEFAULT_STYLES)
        styles.extend(original.findall("{*}numFmts"))
        cell_formats = etree.SubElement(styles, f"{{{_SHEET_NS}}}cellXfs")
        # -- A cell refers to its `xf` by position. An `mc:AlternateContent` holds several versions
        # -- of a single `xf`, so it takes one position too. --
        for child in original.iterfind("{*}cellXfs/*"):
            cell_format = next(child.iter("{*}xf"), child)
            etree.SubElement(
                cell_formats, f"{{{_SHEET_NS}}}xf", numFmtId=cell_format.get("numFmtId", "0")
            )
        with warnings.catch_warnings():
            # -- The new part has the same name as the original, and readers use the last one. This
            # -- avoids decompressing and compressing the rest of the file. --
            warnings.filterwarnings("ignore", message="Duplicate name")
            archive.writestr(_STYLES_PART, etree.tostring(styles))
    return buffer.getvalue()


def _reject_encrypted_workbook(file_bytes: bytes) -> None:
    """Raise `UnprocessableEntityError` for a file that is not an Office file or is encrypted."""
    try:
        office_file = OfficeFile(io.BytesIO(file_bytes))
    except FileFormatError as e:
        raise UnprocessableEntityError("Not a valid XLSX file.") from e

    try:
        is_encrypted = office_file.is_encrypted()
    except struct.error:
        # -- msoffcrypto reads an XLS "Workbook" stream as 4-byte record headers and raises when
        # -- the stream ends in fewer than 4 bytes of padding, as in many files written by
        # -- `xlwt` (nolze/msoffcrypto-tool#83). The FilePass record of an encrypted XLS
        # -- directly follows its BOF record, so the check finds it before any padding.
        is_encrypted = False

    if is_encrypted:
        raise UnprocessableEntityError("XLSX file is password protected.")


class _XlsxPartitionerOptions:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    def __init__(
        self,
        *,
        file_path: Optional[str],
        file: Optional[IO[bytes]],
        find_subtable: bool,
        include_header: bool,
        infer_table_structure: bool,
        include_hidden_sheets: bool = True,
        include_cell_errors: bool = False,
    ):
        self._file_path = file_path
        self._file = file
        self._find_subtable = find_subtable
        self._include_header = include_header
        self._infer_table_structure = infer_table_structure
        self._include_hidden_sheets = include_hidden_sheets
        self._include_cell_errors = include_cell_errors

    @cached_property
    def find_subtable(self) -> bool:
        """True when partitioner should detect and emit separate `Table` elements for subtables.

        A subtable is (roughly) a contiguous rectangle of populated cells bounded by empty rows.
        """
        return self._find_subtable

    @cached_property
    def header_row_idx(self) -> int | None:
        """The index of the row Pandas should treat as column-headings. Either 0 or None."""
        return 0 if self._include_header else None

    @cached_property
    def include_header(self) -> bool:
        """True when column headers should be included in tables."""
        return self._include_header

    @cached_property
    def infer_table_structure(self) -> bool:
        """True when partitioner should compute and apply `text_as_html` metadata."""
        return self._infer_table_structure

    @cached_property
    def last_modified(self) -> Optional[str]:
        """The best last-modified date available, None if no sources are available."""
        return get_last_modified_date(self._file_path) if self._file_path else None

    @cached_property
    def metadata_file_path(self) -> str | None:
        """The best available file-path for this document or `None` if unavailable."""
        return self._file_path

    @cached_property
    def sheets(self) -> dict[str, pd.DataFrame | None]:
        """Worksheets in workbook order; skipped hidden sheets retain a None placeholder."""
        with open_excel_workbook(
            self._file_bytes,
            compact_empty_rows=self.find_subtable,
            for_display=True,
            preserve_error_cells=self._include_cell_errors,
        ) as reader:
            return {
                name: (
                    reader.parse(name, header=self.header_row_idx)
                    if self._include_hidden_sheets or not reader.is_sheet_hidden(name)
                    else None
                )
                for name in reader.sheet_names
            }

    @cached_property
    def _excel_engine(self) -> str:
        """The Pandas engine for this file: "openpyxl" for XLSX (zip), "xlrd" for XLS (OLE)."""
        file_bytes = self._file_bytes
        if file_bytes.startswith(_ZIP_SIGNATURE):
            return "openpyxl"
        if file_bytes.startswith(_OLE_SIGNATURE):
            return "xlrd"
        raise UnprocessableEntityError("Not a valid XLSX or XLS file.")

    @cached_property
    def _file_bytes(self) -> bytes:
        if file := self._file:
            # -- a pipe cannot be rewound; read it once from the current position --
            if not hasattr(file, "seekable") or file.seekable():
                file.seek(0)
            return file.read()
        elif self._file_path:
            with open(self._file_path, "rb") as file:
                return file.read()
        else:
            raise ValueError("Either 'filename' or 'file' argument must be specified.")


class _ConnectedComponent:
    """A collection of cells that are "2d-connected" in a worksheet.

    2d-connected means there is a path from each cell to every other cell by traversing up, down,
    left, or right (not diagonally).
    """

    def __init__(self, worksheet: pd.DataFrame, cell_coordinate_set: set[_CellCoordinate]):
        self._worksheet = worksheet
        self._cell_coordinate_set = cell_coordinate_set

    @cached_property
    def max_x(self) -> int:
        """The right-most column index of the connected component."""
        return self._extents[2]

    def merge(self, other: _ConnectedComponent) -> _ConnectedComponent:
        """Produce new instance with union of cells in `self` and `other`.

        Used to combine regions of workshet that are "overlapping" row-wise but not actually
        2D-connected.
        """
        return _ConnectedComponent(
            self._worksheet, self._cell_coordinate_set.union(other._cell_coordinate_set)
        )

    @cached_property
    def min_x(self) -> int:
        """The left-most column index of the connected component."""
        return self._extents[0]

    @cached_property
    def subtable(self) -> pd.DataFrame:
        """The connected region of the worksheet as a `DataFrame`.

        The subtable is the rectangular region of the worksheet inside the connected-component
        bounding-box. Row-indices and column labels are preserved, not restarted at 0.
        """
        min_x, min_y, max_x, max_y = self._extents
        return self._worksheet.iloc[min_x : max_x + 1, min_y : max_y + 1]

    def columns_with_headers(self, header_columns: set[int]) -> range:
        """Positions of this component's columns and of adjacent ones that only have a heading."""
        top, left, _, right = self._extents
        # -- Only the block directly below the worksheet header can touch its cells. --
        if top == 0:
            while left in header_columns and left - 1 in header_columns:
                left -= 1
            while right in header_columns and right + 1 in header_columns:
                right += 1
        return range(left, right + 1)

    def added_heading_columns(self, header_columns: set[int]) -> set[int]:
        """Positions of the adjacent columns that only have a heading."""
        _, left, _, right = self._extents
        return set(self.columns_with_headers(header_columns)) - set(range(left, right + 1))

    def subtable_with_headers(self, header_columns: set[int]) -> pd.DataFrame:
        """Include adjacent headings even when their columns have no data cells."""
        top, _, bottom, _ = self._extents
        columns = self.columns_with_headers(header_columns)
        return self._worksheet.iloc[top : bottom + 1, columns.start : columns.stop]

    @cached_property
    def _extents(self) -> tuple[int, int, int, int]:
        """Compute bounding box of this connected component."""
        min_x, min_y, max_x, max_y = float("inf"), float("inf"), float("-inf"), float("-inf")
        for x, y in self._cell_coordinate_set:
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
        return int(min_x), int(min_y), int(max_x), int(max_y)


class _ConnectedComponents:
    """The collection of connected-components for a single worksheet.

    "Connected-components" refers to the graph algorithm we use to detect contiguous groups of
    non-empty cells in an excel sheet.
    """

    def __init__(self, worksheet_df: pd.DataFrame):
        self._worksheet_df = worksheet_df

    def __iter__(self) -> Iterator[_ConnectedComponent]:
        return iter(self._connected_components)

    @classmethod
    def from_worksheet_df(cls, worksheet_df: pd.DataFrame) -> Self:
        """Construct from a worksheet dataframe produced by reading Excel with pandas."""
        return cls(worksheet_df)

    def table_columns(self, header_columns: set[int]) -> set[int]:
        """Positions of all columns that appear in a table, whether or not they have values."""
        return {
            column
            for component in self
            if _SubtableParser(component.subtable).core_table is not None
            for column in component.columns_with_headers(header_columns)
        }

    @cached_property
    def _connected_components(self) -> list[_ConnectedComponent]:
        """The `_ConnectedComponent` objects comprising this collection."""
        return list(
            self._merge_overlapping_tables(
                [
                    _ConnectedComponent(self._worksheet_df, cells)
                    for cells in self._iter_connected_node_sets()
                ]
            )
        )

    def _iter_connected_node_sets(self) -> Iterator[set[_CellCoordinate]]:
        """Sets of 4-neighbor connected populated-cell coordinates in row-major order."""
        populated_cell_mask = self._worksheet_df.notna().to_numpy(dtype=bool)
        row_indices, col_indices = np.nonzero(populated_cell_mask)
        row_coordinates, col_coordinates = row_indices.tolist(), col_indices.tolist()
        unvisited_cells = set(zip(row_coordinates, col_coordinates))

        for cell in zip(row_coordinates, col_coordinates):
            if cell not in unvisited_cells:
                continue

            component_node_set: set[_CellCoordinate] = set()
            cells_to_visit = [cell]
            unvisited_cells.remove(cell)

            while cells_to_visit:
                row_idx, col_idx = cells_to_visit.pop()
                component_node_set.add((row_idx, col_idx))

                for neighbor in (
                    (row_idx - 1, col_idx),
                    (row_idx + 1, col_idx),
                    (row_idx, col_idx - 1),
                    (row_idx, col_idx + 1),
                ):
                    if neighbor not in unvisited_cells:
                        continue

                    unvisited_cells.remove(neighbor)
                    cells_to_visit.append(neighbor)

            yield component_node_set

    def _merge_overlapping_tables(
        self, connected_components: list[_ConnectedComponent]
    ) -> Iterator[_ConnectedComponent]:
        """Merge connected-components that overlap row-wise.

        A pair of overlapping components might look like one of these:

            x x x        x x
                x        x x   x x
            x   x   OR         x x
            x
            x x x
        """
        # -- order connected-components by their top row --
        sorted_components = sorted(connected_components, key=lambda x: x.min_x)

        current_cells: set[_CellCoordinate] = set()
        current_max_x: int | None = None

        for component in sorted_components:
            if current_max_x is None or component.min_x > current_max_x:
                if current_max_x is not None:
                    yield _ConnectedComponent(self._worksheet_df, current_cells)
                current_cells = set(component._cell_coordinate_set)
                current_max_x = component.max_x
            else:
                # -- accumulate once, without copying and rescanning the growing union --
                current_cells.update(component._cell_coordinate_set)
                current_max_x = max(current_max_x, component.max_x)

        # -- flush last component --
        if current_max_x is not None:
            yield _ConnectedComponent(self._worksheet_df, current_cells)


class _SubtableParser:
    """Distinguishes core-table from leading and trailing title rows in a subtable.

    A *subtable* is a contiguous block of populated cells in the spreadsheet. Leading or trailing
    rows of that block containing only one populated cell are called "single-cell rows" and are
    not considered part of the core table. These are each emitted separately as a `Text`-subtype
    element.
    """

    def __init__(self, subtable: pd.DataFrame):
        self._subtable = subtable

    @cached_property
    def core_table(self) -> pd.DataFrame | None:
        """The part between the leading and trailing single-cell rows, if any."""
        core_table_start = len(self._leading_single_cell_row_indices)

        # -- if core-table start is the end of table, there is no core-table
        # -- (all rows are single-cell)
        if core_table_start == len(self._subtable):
            return None

        # -- assert: there is at least one core-table row (leading single-cell rows greedily
        # -- consumes all consecutive single-cell rows.

        core_table_stop = len(self._subtable) - len(self._trailing_single_cell_row_indices)

        # -- core-table is what's left in-between --
        return self._subtable[core_table_start:core_table_stop]

    def iter_leading_single_cell_rows_texts(self) -> Iterator[str]:
        """Generate the cell-text for each leading single-cell row."""
        for row_idx in self._leading_single_cell_row_indices:
            yield self._subtable.iloc[row_idx].dropna().iloc[0]  # pyright: ignore

    def iter_trailing_single_cell_rows_texts(self) -> Iterator[str]:
        """Generate the cell-text for each trailing single-cell row."""
        for row_idx in self._trailing_single_cell_row_indices:
            yield self._subtable.iloc[row_idx].dropna().iloc[0]  # pyright: ignore

    @cached_property
    def _leading_single_cell_row_indices(self) -> tuple[int, ...]:
        """Index of each leading single-cell row in subtable, in top-down order."""

        def iter_leading_single_cell_row_indices() -> Iterator[int]:
            for next_row_idx, idx in enumerate(self._single_cell_row_indices):
                if idx != next_row_idx:
                    return
                yield next_row_idx

        return tuple(iter_leading_single_cell_row_indices())

    @cached_property
    def _single_cell_row_indices(self) -> tuple[int, ...]:
        """Index of each single-cell row in subtable, in top-down order."""

        def iter_single_cell_row_idxs() -> Iterator[int]:
            for idx, (_, row) in enumerate(self._subtable.iterrows()):
                if row.count() != 1:
                    continue
                yield idx

        return tuple(iter_single_cell_row_idxs())

    @cached_property
    def _trailing_single_cell_row_indices(self) -> tuple[int, ...]:
        """Index of each trailing single-cell row in subtable, in top-down order."""
        # -- if all subtable rows are single-cell, then by convention they are all leading --
        if len(self._leading_single_cell_row_indices) == len(self._subtable):
            return ()

        def iter_trailing_single_cell_row_indices() -> Iterator[int]:
            """... moving from end upward ..."""
            next_row_idx = len(self._subtable) - 1
            for idx in self._single_cell_row_indices[::-1]:
                if idx != next_row_idx:
                    return
                yield next_row_idx
                next_row_idx -= 1

        return tuple(reversed(list(iter_trailing_single_cell_row_indices())))


# -- the most empty rows `_RowCompactingOpenpyxlReader` keeps before a worksheet's first value --
_LEADING_EMPTY_ROWS_KEPT = 2


class _DisplayXlrdReader(XlrdReader):
    """Recover the shortest representation of large BIFF doubles before parsing headers or data."""

    def get_sheet_data(self, sheet: Any, file_rows_needed: int | None = None) -> list[list[Any]]:
        rows = super().get_sheet_data(sheet, file_rows_needed)
        for row in rows:
            for index, value in enumerate(row):
                # xlrd supplies numbers as doubles. Pandas expands whole-valued doubles to
                # ints, so converting one back to float here recovers the original exactly.
                if isinstance(value, int) and abs(value) > 2**53:
                    row[index] = str(float(value)).removesuffix(".0")
        return rows


class _RowCompactingOpenpyxlReader(OpenpyxlReader):
    """Pandas' openpyxl reader, but each run of empty rows is read as a single empty row.

    A worksheet whose used-range is stretched by a far-away cell, such as one value at row 1M below
    a small table, otherwise becomes a data-frame of mostly empty rows. Keeping one empty row per
    run preserves everything subtable detection depends on: which cells are adjacent (the connected
    components and the subtables cut from them), row-wise overlap between components, column dtype
    inference (a column that had an empty cell still has one) and the header row. A leading run
    keeps up to two empty rows, because the header row can consume the first and the column dtypes
    still need the empty data row after it. A subtable never contains an all-empty row, so its
    output is unchanged. A whole worksheet does render its empty rows, so it is not read this way.
    """

    def __init__(
        self,
        source: Any,
        *,
        compact_empty_rows: bool = True,
        for_display: bool = False,
        preserve_error_cells: bool = False,
    ):
        super().__init__(source)
        self._compact_empty_rows = compact_empty_rows
        self._for_display = for_display
        self._preserve_error_cells = preserve_error_cells
        # -- many cells share a number format, so each one is parsed once per workbook --
        self._date_only_by_format: dict[str, bool] = {}
        # -- the worksheet row of each row kept from the last worksheet --
        self.kept_rows: Sequence[int] = range(sys.maxsize)

    def _convert_cell(self, cell: Any) -> Any:
        if self._preserve_error_cells and cell.value is not None and cell.data_type == TYPE_ERROR:
            return cell.value
        # openpyxl distinguishes integer XML tokens from doubles. Preserve that distinction
        # before Pandas expands a large whole-valued double into a long integer.
        if self._for_display and isinstance(cell.value, float) and abs(cell.value) > 2**53:
            return str(cell.value).removesuffix(".0")
        # Excel stores a date as a day at midnight, which openpyxl reads as a `datetime`. Only the
        # cell's number format tells it apart from a point in time, and Pandas does not keep that.
        if (
            self._for_display
            and isinstance(cell.value, dt.datetime)
            and cell.value.time() == dt.time()
            and self._shows_only_a_date(cell)
        ):
            return cell.value.date()
        return super()._convert_cell(cell)

    def _shows_only_a_date(self, cell: Any) -> bool:
        try:
            number_format = cell.number_format
        except IndexError:  # -- the cell's style is not in the workbook --
            return False
        if number_format not in self._date_only_by_format:
            self._date_only_by_format[number_format] = _is_date_only_format(number_format)
        return self._date_only_by_format[number_format]

    def get_sheet_data(self, sheet: Any, file_rows_needed: int | None = None) -> list[list[Any]]:
        if not self._compact_empty_rows or file_rows_needed is not None:
            return super().get_sheet_data(sheet, file_rows_needed)

        if self.book.read_only:
            sheet.reset_dimensions()

        data: list[list[Any]] = []
        kept_rows = self.kept_rows = array("L")
        last_row_with_data = -1
        empty_rows_in_run, empty_rows_to_keep = 0, _LEADING_EMPTY_ROWS_KEPT
        for row_idx, row in enumerate(sheet.rows):
            converted_row = [self._convert_cell(cell) for cell in row]
            # -- trim trailing empty cells, as Pandas does --
            while converted_row and converted_row[-1] == "":
                converted_row.pop()
            if converted_row:
                last_row_with_data = len(data)
                empty_rows_in_run, empty_rows_to_keep = 0, 1
            elif empty_rows_in_run >= empty_rows_to_keep:
                continue
            else:
                empty_rows_in_run += 1
            data.append(converted_row)
            kept_rows.append(row_idx)

        # -- trim trailing empty rows and pad the rest to the widest row, as Pandas does --
        data = data[: last_row_with_data + 1]
        if not data:
            return data
        max_width = max(len(row) for row in data)
        return [row + [""] * (max_width - len(row)) for row in data]


def _check_worksheet_cell_count(
    file_bytes: bytes, engine: str, max_cells: int, compact_empty_rows: bool
) -> None:
    """Raise `UnprocessableEntityError` when the worksheets' data-frames would exceed `max_cells`.

    The count is the sum across worksheets of the `rows x columns` shape Pandas would allocate,
    measured without materializing any cells. It raises as soon as the running total passes
    `max_cells`, so the scan itself never reads further than needed.
    """
    total_cells = 0
    cells_by_sheet: dict[int, int] = {}
    for sheet_idx, sheet_name, n_rows, n_cols in _iter_worksheet_shapes(
        file_bytes, engine, compact_empty_rows
    ):
        # -- a later shape for the same worksheet supersedes the earlier, partial one --
        total_cells += n_rows * n_cols - cells_by_sheet.get(sheet_idx, 0)
        cells_by_sheet[sheet_idx] = n_rows * n_cols
        if total_cells > max_cells:
            raise UnprocessableEntityError(
                f"Spreadsheet exceeds the maximum of {max_cells:,} worksheet cells"
                f" (XLSX_MAX_CELLS): worksheet '{sheet_name}' spans at least {n_rows:,} rows"
                f" x {n_cols:,} columns."
            )


def _iter_worksheet_shapes(
    file_bytes: bytes, engine: str, compact_empty_rows: bool
) -> Iterator[tuple[int, str, int, int]]:
    """Generate `(sheet_idx, sheet_name, n_rows, n_cols)` per worksheet, as it would be read.

    With `compact_empty_rows` the shape is the one `_RowCompactingOpenpyxlReader` reads, otherwise
    the one Pandas' own reader does.

    For XLSX the shape grows while the worksheet is streamed, so a partial shape is generated each
    time it grows and the caller can stop early. The last shape generated for each worksheet is its
    full shape.
    """
    if engine == "xlrd":
        # -- Pandas' xlrd reader does not trim, its data-frame is exactly `nrows x ncols`. Ragged
        # -- rows and on-demand loading keep this scan proportional to the populated cells.
        book = xlrd.open_workbook(file_contents=file_bytes, on_demand=True, ragged_rows=True)
        try:
            for sheet_idx in range(book.nsheets):
                sheet = book.sheet_by_index(sheet_idx)
                yield sheet_idx, sheet.name, sheet.nrows, sheet.ncols
                book.unload_sheet(sheet_idx)
        finally:
            book.release_resources()
        return

    # -- Load exactly as the openpyxl readers do. They ignore the stored `<dimension>` and trim
    # -- trailing empty rows and cells, so the shape spans the last row and column with a value,
    # -- or compacts each run of empty rows as `_RowCompactingOpenpyxlReader` does. Read-only
    # -- mode streams the XML and generates rows missing from it as empty tuples, so the gap
    # -- before a far-away cell costs next to nothing.
    workbook = openpyxl.load_workbook(
        io.BytesIO(file_bytes), read_only=True, data_only=True, keep_links=False
    )
    try:
        for sheet_idx, worksheet in enumerate(workbook.worksheets):
            worksheet.reset_dimensions()  # pyright: ignore[reportAttributeAccessIssue]
            n_rows, n_cols, last_row_with_data = 0, 0, 0
            for row in worksheet.iter_rows():
                # -- the last cell in this row holding a value, if any --
                last_cell = next((c for c in reversed(row) if c.value not in (None, "")), None)
                if last_cell is None:
                    continue
                empty_rows = last_cell.row - last_row_with_data - 1
                if compact_empty_rows:
                    empty_rows = min(empty_rows, 1 if n_rows else _LEADING_EMPTY_ROWS_KEPT)
                n_rows += empty_rows + 1
                last_row_with_data = last_cell.row
                n_cols = max(n_cols, last_cell.column)
                yield sheet_idx, worksheet.title, n_rows, n_cols
            yield sheet_idx, worksheet.title, n_rows, n_cols
    finally:
        workbook.close()


# -- limits for all drawings of a workbook together. Opening a drawing costs bytes too, because a
# -- workbook can refer to any number of empty or missing ones, or to one of them any number of
# -- times. --
_MAX_DRAWING_BYTES = 5_000_000
_MAX_DRAWING_PARAGRAPHS = 10_000
_MAX_DRAWING_DEPTH = 256
_DRAWING_OPEN_BYTES = 1_000
_DRAWING_CHUNK_BYTES = 16_384

# -- what a broken drawing can raise. Anything else reaches the caller, like the time limit of a job
# -- when its error is a TimeoutError or derives directly from Exception. --
_UNREADABLE_DRAWING_ERRORS = (
    expat.ExpatError,
    zipfile.BadZipFile,
    zlib.error,
    struct.error,
    ArithmeticError,
    EOFError,
    LookupError,
    OSError,
    RuntimeError,
    SyntaxError,  # -- from both XML parsers that openpyxl can use --
    ValueError,
)

_BELOW_ALL_CELLS = (sys.maxsize, 0)


class _DrawingReader:
    """Reads the text of the text boxes and shapes on the worksheets of an XLSX workbook.

    `_read_paragraphs` is the only place that opens a drawing. It takes the cost of each step from
    the limit before that step, so a step that fails or gives no text is limited too. The XML and
    its parser are released when it returns.
    """

    def __init__(self, reader: ExcelWorkbookReader):
        self._book = reader._reader.book
        self._bytes_left = _MAX_DRAWING_BYTES
        self._paragraphs_left = _MAX_DRAWING_PARAGRAPHS
        self._is_cut_off = False
        self._cut_off_at = ""
        self._n_unreadable = 0
        self._first_unreadable: tuple[str, str, str] | None = None

    def read(self, sheet_name: str) -> list[tuple[int, type[Text], str]]:
        """The worksheet row, from 0, the element type and the text of each paragraph, in order."""
        if self._is_cut_off:
            return []
        paragraphs: list[tuple[tuple[int, int], type[Text], str]] = []
        paths_read: set[str] = set()
        for folder, target in self._read_or_skip(
            "relationships", sheet_name, self._drawing_targets, sheet_name
        ):
            paragraphs += self._read_or_skip(
                target, sheet_name, self._read_paragraphs, folder, target, paths_read
            )
            if self._is_cut_off:
                self._cut_off_at = sheet_name
                break
        paragraphs.sort(key=itemgetter(0))
        return [(row, element_type, text) for (row, _), element_type, text in paragraphs]

    def log_missing_text(self) -> None:
        """Warn once for the whole workbook. The names and the error can be of any length."""
        if self._first_unreadable:
            logger.warning(
                "Skipped %d unreadable drawing(s). First %.200r on worksheet %.100r: %.200s",
                self._n_unreadable,
                *self._first_unreadable,
            )
        if self._is_cut_off:
            logger.warning(
                "The drawings of this workbook reach the limit for reading them. Their text is cut"
                " off from worksheet %.100r on.",
                self._cut_off_at,
            )

    def _read_or_skip(
        self, part: str, sheet_name: str, read: Callable[..., list[Any]], *args: Any
    ) -> list[Any]:
        """All that is read for the drawings passes here, so it can't take the cells with it."""
        try:
            return read(*args)
        except TimeoutError:
            raise
        except _UNREADABLE_DRAWING_ERRORS as e:
            self._n_unreadable += 1
            self._first_unreadable = self._first_unreadable or (part, sheet_name, repr(e))
            return []

    def _drawing_targets(self, sheet_name: str) -> list[tuple[str, str]]:
        """The folder of the worksheet and the target as written, for each drawing it refers to."""
        if isinstance(self._book, xlrd.book.Book):
            return []
        archive = self._book._archive
        sheet_path = self._book[sheet_name]._worksheet_path
        rels_path = get_rels_path(sheet_path)
        if rels_path not in archive.NameToInfo:
            return []
        # -- openpyxl has already read these relationships, but each hyperlink is one of them and
        # -- its objects for them are slow. Its own parser accepts what it has accepted before. --
        rels = fromstring(archive.read(rels_path))
        folder = "/" + posixpath.dirname(sheet_path)
        targets: list[tuple[str, str]] = []
        bytes_left = self._bytes_left
        for rel in rels:
            if (
                # -- lxml passes these too, and looks for attributes in their text --
                isinstance(rel, etree._ProcessingInstruction)
                or rel.get("Type") != SpreadsheetDrawing._rel_type
                or rel.get("TargetMode") == "External"
            ):
                continue
            target = rel.get("Target", "")
            targets.append((folder, target))
            # -- the first one beyond the limit is where the reading stops --
            if bytes_left <= 0:
                break
            bytes_left -= self._opening_cost(folder, target)
        return targets

    @staticmethod
    def _opening_cost(folder: str, target: str) -> int:
        """In bytes. The two names can be of any length too."""
        return max(_DRAWING_OPEN_BYTES, len(folder) + len(target))

    def _read_paragraphs(
        self, folder: str, target: str, paths_read: set[str]
    ) -> list[tuple[tuple[int, int], type[Text], str]]:
        """The row and column, element type and text of each paragraph in the drawing at `target`.

        When a limit is reached, these are the paragraphs that end before it. There are none when
        the worksheet refers to the same drawing again.
        """
        if self._bytes_left <= 0:
            self._is_cut_off = True
            return []
        self._bytes_left -= self._opening_cost(folder, target)
        # -- a target is relative to the folder of the worksheet, or starts with "/" --
        path = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
        if path in paths_read:
            return []
        paths_read.add(path)
        archive = self._book._archive
        info = archive.getinfo(path)
        # -- the only two that the Office format allows, and `zipfile` reads them in small pieces --
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ValueError("unsupported compression")
        drawing = _DrawingText(self._paragraphs_left)
        parser = drawing.new_parser()
        bytes_left = self._bytes_left
        n_xml_bytes = 0
        with archive.open(info) as file:
            is_at_end = False
            while not (is_at_end or self._is_cut_off):
                # -- one byte over the limit tells whether there is more to read --
                size = min(_DRAWING_CHUNK_BYTES, max(self._bytes_left, 0) + 1)
                n_xml_bytes += size
                try:
                    chunk = file.read(size)
                    n_xml_bytes += len(chunk) - size
                finally:
                    # -- compressed data can be larger than the XML that comes out of it --
                    n_compressed_bytes = info.compress_size - file._compress_left
                    self._bytes_left = bytes_left - max(n_xml_bytes, n_compressed_bytes)
                is_at_end = not chunk
                parser.Parse(chunk, is_at_end)
                self._is_cut_off = self._bytes_left < 0 or drawing.is_full
        self._paragraphs_left -= len(drawing.paragraphs)
        return drawing.paragraphs


# -- the elements on the way to the text of a shape, each with the children to read. `Choice` is the
# -- only part of `AlternateContent` here, because the fallback for a slicer or newer chart is a box
# -- saying it cannot be shown. --
_ANCHORS = ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor")
_SHAPES = (*_ANCHORS, "AlternateContent", "grpSp", "sp")
_BULLETS = ("buChar", "buAutoNum", "buBlip")
_CHILDREN_TO_READ = {
    "drawing": _SHAPES,
    **dict.fromkeys(_ANCHORS, ("from", *_SHAPES)),
    "from": ("row", "col"),
    "AlternateContent": ("Choice",),
    "Choice": _SHAPES,
    "grpSp": _SHAPES,
    "sp": ("txBody",),
    "txBody": ("p",),
    "p": ("pPr", "r", "fld", "br"),
    "pPr": _BULLETS,
    "r": ("t",),
    "fld": ("t",),
}


class _DrawingText:
    """Collects the paragraphs of one drawing while its XML arrives, without keeping the XML.

    A paragraph is added at its end tag, so a part of one is never taken for the whole.
    """

    def __init__(self, max_paragraphs: int):
        self.paragraphs: list[tuple[tuple[int, int], type[Text], str]] = []
        self.is_full = False
        self._max_paragraphs = max_paragraphs
        self._path: list[str] = []
        self._skipped_depth = 0
        self._position = _BELOW_ALL_CELLS
        self._from: dict[str, str] = {}
        self._element_type: type[Text] = Text
        # -- the pieces of the current text, joined once because there can be a million of them --
        self._text: list[str] = []

    def new_parser(self) -> Any:
        """An XML parser that passes what it reads to this object.

        Expat is used because lxml keeps each new tag name for as long as the process runs. The
        parser is not kept here, because the two would then refer to each other and stay in memory.
        """
        # -- without a dictionary that keeps each name, and one of the attributes of each tag --
        parser = expat.ParserCreate(None, None, None)
        parser.ordered_attributes = True
        parser.buffer_text = True
        parser.XmlDeclHandler = self._on_xml_declaration
        parser.StartDoctypeDeclHandler = self._on_doctype
        parser.StartElementHandler = self._on_start
        parser.EndElementHandler = self._on_end
        parser.CharacterDataHandler = self._on_text
        return parser

    def _on_xml_declaration(self, _: str, encoding: str | None, __: int) -> None:
        # -- the only two that the Office format allows. Python keeps each name it doesn't know. --
        if encoding and encoding.upper() not in ("UTF-8", "UTF-16"):
            raise ValueError("unsupported encoding")

    def _on_doctype(self, *_: Any) -> None:
        raise ValueError("a drawing cannot have a document type")

    def _on_start(self, tag: str, _: list[str]) -> None:
        if len(self._path) + self._skipped_depth >= _MAX_DRAWING_DEPTH:
            raise ValueError("the elements of the drawing are nested too deep")
        name = tag.rpartition(":")[2] if self._path else "drawing"
        if self._skipped_depth or (
            self._path and name not in _CHILDREN_TO_READ.get(self._path[-1], ())
        ):
            self._skipped_depth += 1
            return
        self._path.append(name)
        if name in _ANCHORS:
            self._position = _BELOW_ALL_CELLS
        elif name == "from":
            self._from = {}
        elif name in ("row", "col"):
            self._text = []
        elif name == "p":
            self._element_type, self._text = Text, []
        elif name == "br":
            self._text.append("\n")
        elif name in _BULLETS:
            self._element_type = ListItem

    def _on_text(self, text: str) -> None:
        if not self._skipped_depth and self._path[-1] in ("t", "row", "col"):
            self._text.append(text)

    def _on_end(self, _: str) -> None:
        if self._skipped_depth:
            self._skipped_depth -= 1
            return
        name = self._path.pop()
        if name in ("row", "col"):
            self._from[name] = "".join(self._text)
        elif name == "from":
            try:
                self._position = int(self._from["row"]), int(self._from["col"])
            except (KeyError, ValueError):
                self._position = _BELOW_ALL_CELLS
        elif name == "Choice":
            # -- the first choice is the one to read --
            self._path[-1] = "read"
        elif name == "p" and (text := "".join(self._text).strip()):
            if len(self.paragraphs) < self._max_paragraphs:
                self.paragraphs.append((self._position, self._element_type, text))
            else:
                self.is_full = True


def _create_element(text: str) -> Element:
    """Create `Text`-subtype document element appropriate to `text`."""
    if is_bulleted_text(text):
        return ListItem(text=clean_bullets(text))
    elif is_possible_numbered_list(text):
        return ListItem(text=text)
    elif is_possible_narrative_text(text):
        return NarrativeText(text=text)
    elif is_possible_title(text):
        return Title(text=text)
    else:
        return Text(text=text)


def _get_metadata(
    sheet_name: str, page_number: int, opts: _XlsxPartitionerOptions
) -> ElementMetadata:
    return ElementMetadata(
        page_name=sheet_name,
        page_number=page_number,
        filename=opts.metadata_file_path,
        last_modified=opts.last_modified,
    )
