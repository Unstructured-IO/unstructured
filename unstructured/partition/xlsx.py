"""Partitioner for Excel 2007+ (XLSX) spreadsheets."""

from __future__ import annotations

import datetime as dt
import io
import math
import posixpath
import re
import struct
import warnings
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property
from itertools import zip_longest
from typing import IO, Any, Iterator, Optional

import numpy as np
import openpyxl
import pandas as pd
import xlrd
from lxml import etree
from msoffcrypto import OfficeFile
from msoffcrypto.exceptions import FileFormatError
from openpyxl.cell.cell import TYPE_ERROR
from openpyxl.utils.cell import column_index_from_string, get_column_letter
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
        for page_number, sheet_name in enumerate(reader.sheet_names, start=starting_page_number):
            if not include_hidden_sheets and reader.is_sheet_hidden(sheet_name):
                continue
            # The exhausted generator releases the frame and subtable views before the next
            # parse. Keeping them in this loop would retain the previous sheet during that read.
            elements.extend(
                _partition_sheet(
                    reader.parse(sheet_name, header=opts.header_row_idx),
                    sheet_name,
                    page_number,
                    opts,
                )
            )

    if opts._excel_engine == "openpyxl":
        # -- a diagnostic, and only XLSX keeps its formulas where one can read them. It runs
        # -- here, once, after the loop above has released the last worksheet frame, so that
        # -- what it reads cannot add to that peak --
        _warn_on_formula_cells_without_saved_results(opts._file_bytes)

    return elements


def _partition_sheet(
    sheet: pd.DataFrame, sheet_name: str, page_number: int, opts: _XlsxPartitionerOptions
) -> Iterator[Element]:
    """Partition one worksheet without retaining its frame while the next sheet is read."""
    # Header-only sheets have no populated data cells for component detection.
    check_header = opts.find_subtable and opts.include_header
    header_only = check_header and sheet.empty and len(sheet.columns) > 0
    header_columns: set[int] = set()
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
            yield Text(
                text=str(sheet.columns[first]),
                metadata=_get_metadata(sheet_name, page_number, opts),
            )
    if not opts.find_subtable or header_only:
        text, html = _render_table(sheet, opts)
        if not text or (header_only and not text.strip()):
            return
        metadata = _get_metadata(sheet_name, page_number, opts)
        metadata.text_as_html = html
        yield Table(text=text, metadata=metadata)
        return

    components = _ConnectedComponents.from_worksheet_df(sheet)
    for component in components:
        subtable = component.subtable_with_headers(header_columns)
        subtable_parser = _SubtableParser(subtable)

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
            yield Table(text=text, metadata=metadata)

        # -- emit each leading single-cell row as its own `Text`-subtype element --
        for content in subtable_parser.iter_leading_single_cell_rows_texts():
            element = _create_element(str(content))
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            yield element

        core_table = subtable_parser.core_table
        if core_table is not None:
            text, html = _render_table(core_table, opts)
            element = Table(text=text)
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            element.metadata.text_as_html = html
            yield element

        # -- no core-table is emitted if it's empty (all rows are single-cell rows) --
        for content in subtable_parser.iter_trailing_single_cell_rows_texts():
            element = _create_element(str(content))
            element.metadata = _get_metadata(sheet_name, page_number, opts)
            yield element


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


# -- the most unevaluated formula cells one warning names before eliding the rest --
_UNEVALUATED_FORMULA_CELLS_NAMED = 10

# -- the worksheet element is the only thing above its sheet data --
_SHEET_DATA_DEPTH = 2

# -- the one cell type whose cached `<v>` is the formula's own string result, so that an empty
# -- one is a blank result rather than a missing one. A `t="s"` cell's `<v>` is an index into
# -- the shared-string table and a `t="inlineStr"` cell keeps its text in `<is>`, so neither
# -- has a result to read from an empty `<v>` --
_CALCULATED_STRING_CELL_TYPE = "str"

# -- the SpreadsheetML main namespace, and the empty one a generator may leave a part in. An
# -- element outside both belongs to some other vocabulary, such as an extension list's --
_SPREADSHEET_NAMESPACES = frozenset(
    {"", "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
)

# -- control characters are escaped out of a worksheet title before it reaches a log message,
# -- so that a title holding a newline cannot spread one warning over several lines of a
# -- plain-text log. NEL and the two Unicode separators are escaped for the same reason: they
# -- are outside the C0 range, but `str.splitlines` breaks on all three and so do the readers
# -- of a line-oriented log --
_CONTROL_CHARACTER_ESCAPES: dict[int, str] = {
    **{c: f"\\x{c:02x}" for c in (*range(0x20), 0x7F, 0x85)},
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}

# -- Excel's own limit on the length of a worksheet name. Neither the file format nor the
# -- read-only reader applies it, so a title is cut to it before it reaches a message and the
# -- cut is marked. Cutting before escaping keeps an escape sequence whole and bounds the
# -- escaped title at four characters for each character kept --
_WORKSHEET_TITLE_CHARACTERS = 31

# -- the one `id` attribute of a sheet record that names a relationship. A record may also
# -- carry an `id` of an extension's own, and openpyxl reads this namespace alone, so matching
# -- any namespaced `id` could take an extension's value for the worksheet's relationship --
_RELATIONSHIP_ID_ATTRIBUTE = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
)

# -- content types a spreadsheet's main workbook part can carry: workbook and template, each
# -- with and without macros --
_WORKBOOK_CONTENT_TYPES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml",
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
        "application/vnd.ms-excel.template.macroEnabled.main+xml",
    }
)


def _warn_on_formula_cells_without_saved_results(file_bytes: bytes) -> None:
    """Warn for each worksheet whose formula cells read as empty for lack of a saved result.

    Files written by openpyxl, or by pandas and other generators that do not calculate, store
    each formula without a computed value. Reading uses cached-value mode, where such a cell is
    indistinguishable from an empty one, so its value silently disappears from the partitioned
    output and its row can fall out of its table. Each worksheet's XML is byte-scanned for a
    formula tag and, only when one may be present, parsed into a target that holds no document
    tree, keeps a bounded sample of coordinates, and loads no other workbook parts.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zip_file:
            for sheet_title, member_name in _worksheet_members(zip_file):
                title = _worksheet_title_for_logging(sheet_title)
                try:
                    if _worksheet_holds_no_formula_tag(zip_file, member_name):
                        continue
                    count, named_cells = _find_unevaluated_formula_cells(zip_file, member_name)
                except Exception:
                    # -- one unreadable worksheet leaves the others diagnosed --
                    logger.debug(
                        f"formula-cell diagnostic failed on worksheet '{title}'",
                        exc_info=True,
                    )
                    continue
                if not count:
                    continue
                named = ", ".join(named_cells)
                if count > len(named_cells):
                    named += f" and {count - len(named_cells)} more"
                logger.warning(
                    f"worksheet '{title}': {count} formula cell(s) have no saved"
                    f" result and are read as empty: {named}. Recalculate and save the"
                    f" workbook to include the computed values."
                )
    except Exception:  # -- a diagnostic never fails the partitioning that ran it --
        logger.debug("formula-cell diagnostic failed", exc_info=True)


def _worksheet_title_for_logging(sheet_title: str) -> str:
    """The worksheet title as a log message carries it, cut to Excel's limit and escaped.

    A workbook can name a worksheet well past the 31 characters Excel allows, and the
    read-only reader hands the name over as the file writes it, so a service partitioning
    uploaded workbooks would otherwise write one unbounded record for each affected sheet.
    """
    if len(sheet_title) > _WORKSHEET_TITLE_CHARACTERS:
        sheet_title = sheet_title[:_WORKSHEET_TITLE_CHARACTERS] + "..."
    return sheet_title.translate(_CONTROL_CHARACTER_ESCAPES)


def _iter_part_elements(
    zip_file: zipfile.ZipFile,
    member_name: str,
    name: str,
    *,
    namespaces: frozenset[str] | None = None,
    ancestry: tuple[str, ...] = (),
) -> Iterator[etree._Element]:
    """Generate each `name` element of a package part, holding one of them at a time.

    Every element is released as the parse passes it, along with the siblings already read,
    whether or not it is one of those asked for. Filtering the parser's events to the wanted
    name alone was not enough: the rest of the part was still built and stayed resident until
    the parse ended, and a manifest read for a handful of attributes can carry megabytes the
    diagnostic has no use for -- an extension subtree after the sheet list, say -- at the point
    where the worksheet frames are already in memory. A comment and a processing instruction
    raise no end event, so neither could be released that way and a run of them stayed attached
    to the root for the whole parse; the parser drops both instead of building them.

    `namespaces` and `ancestry`, where given, keep a record to the vocabulary it belongs to and
    to the place the schema puts it, so that a copy of it carried inside a foreign extension is
    read as the extension's own business rather than as the part's.

    The parser resolves no entities, loads no DTD, and reaches no network: lxml resolves
    internal entities by default, and openpyxl disables that for the same parts, so a package
    carrying an internal DTD cannot make this expand text the ordinary reader never reads.
    An unresolved entity reference still builds a node, and that node raises no end event, so
    releasing it as the parse passes it is not possible either and a run of them after the
    part's last element child would stay attached to the root until the parse ended. A part of
    a spreadsheet package has no use for a document type declaration, so one is refused here
    as the worksheet scan refuses it, before any content has been built.
    """
    with zip_file.open(member_name) as stream:
        parse = etree.iterparse(
            stream,
            events=("start", "end"),
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
            huge_tree=False,
            remove_comments=True,
            remove_pis=True,
        )
        for event, element in parse:
            if event == "start":
                # -- the prolog is read by the time the root element starts, so the one check
                # -- below runs before an entity reference can have been built --
                if element.getparent() is None and element.getroottree().docinfo.doctype:
                    raise ValueError(f"'{member_name}' carries a document type declaration")
                continue
            if _element_is_the_record_wanted(element, name, namespaces, ancestry):
                yield element
            element.clear()
            parent = element.getparent()
            if parent is not None:
                while element.getprevious() is not None:
                    del parent[0]


def _element_is_the_record_wanted(
    element: etree._Element,
    name: str,
    namespaces: frozenset[str] | None,
    ancestry: tuple[str, ...],
) -> bool:
    """True when the element is the named one, in a wanted namespace, where the schema puts it.

    With an `ancestry` the whole chain up to the root is matched, so a `sheet` record is read
    only as `workbook/sheets/sheet`. A foreign extension may carry records of its own naming,
    and a worksheet of the package at that: each would otherwise be scanned a second time and
    warned about under whatever name the extension gave it.
    """
    candidate: etree._Element | None = element
    for expected_name in (name, *reversed(ancestry)):
        # -- a comment or processing instruction carries a callable rather than a name --
        if candidate is None or not isinstance(candidate.tag, str):
            return False
        namespace, _, local_name = candidate.tag.rpartition("}")
        if local_name != expected_name:
            return False
        if namespaces is not None and namespace.lstrip("{") not in namespaces:
            return False
        candidate = candidate.getparent()
    return candidate is None if ancestry else True


def _worksheet_members(zip_file: zipfile.ZipFile) -> list[tuple[str, str]]:
    """`(title, zip-member name)` for each worksheet, in workbook order.

    The mapping comes from the workbook part and its relationships alone, so no shared-string,
    style, or external-link parts are read. A worksheet is recognized by its relationship type
    rather than by the directory its part happens to sit in, and its target is resolved against
    the workbook part, as a reader resolves it. A sheet record names its relationship in the
    relationship namespace, and only that attribute is read, so an extension attribute of the
    same local name cannot stand in for it. The list is complete before it is returned, so
    none of the manifest parsing is still resident while the worksheets are scanned.
    """
    workbook_name = _workbook_member_name(zip_file)
    workbook_dir, workbook_file = posixpath.split(workbook_name)
    rels_name = posixpath.join(workbook_dir, "_rels", f"{workbook_file}.rels")

    members_by_rel_id: dict[str, str] = {}
    for relationship in _iter_part_elements(zip_file, rels_name, "Relationship"):
        if relationship.get("TargetMode") == "External":
            continue
        if not (relationship.get("Type") or "").endswith("/worksheet"):
            continue
        target = relationship.get("Target") or ""
        if target.startswith("/"):
            member = target[1:]
        else:
            member = posixpath.normpath(posixpath.join(workbook_dir, target))
        members_by_rel_id[relationship.get("Id") or ""] = member

    member_names = set(zip_file.namelist())
    worksheets: list[tuple[str, str]] = []
    for sheet in _iter_part_elements(
        zip_file,
        workbook_name,
        "sheet",
        namespaces=_SPREADSHEET_NAMESPACES,
        ancestry=("workbook", "sheets"),
    ):
        rel_id = sheet.get(_RELATIONSHIP_ID_ATTRIBUTE) or ""
        member = members_by_rel_id.get(rel_id, "")
        if member in member_names:
            worksheets.append((sheet.get("name") or "", member))
    return worksheets


def _workbook_member_name(zip_file: zipfile.ZipFile) -> str:
    """The zip-member name of the workbook part, as a reader discovers it.

    The package manifest names the part, and a writer is free to put it anywhere; the
    conventional `xl/workbook.xml` is only the common choice. Reading the manifest keeps the
    diagnostic on the same part openpyxl partitions, so a relocated workbook is still
    diagnosed. A package that overrides nothing because it redefines the default content type
    for XML leaves the conventional name as the only candidate.
    """
    for override in _iter_part_elements(zip_file, "[Content_Types].xml", "Override"):
        if (override.get("ContentType") or "") in _WORKBOOK_CONTENT_TYPES:
            return (override.get("PartName") or "").lstrip("/")
    return "xl/workbook.xml"


def _worksheet_holds_no_formula_tag(zip_file: zipfile.ZipFile, member_name: str) -> bool:
    """True only when the worksheet XML provably holds no formula (`<f>`) tag.

    The search is for the bytes of a formula tag, read in fixed-size chunks, with and without a
    namespace prefix. A multi-byte encoding interleaves those bytes with padding, so finding
    nothing proves nothing there and the worksheet is parsed instead of skipped.
    """
    with zip_file.open(member_name) as stream:
        overlap = b""
        first_chunk = True
        while chunk := stream.read(1 << 16):
            if first_chunk:
                if b"\x00" in chunk[:64]:  # -- UTF-16 or UTF-32, with or without a BOM --
                    return False
                first_chunk = False
            window = overlap + chunk
            if b"<f" in window or b":f" in window:
                return False
            overlap = chunk[-1:]
    return True


class _UnevaluatedFormulaCellFinder:
    """Parse target counting a worksheet's formula cells that hold no saved result.

    A parse target receives the document as events and builds no tree, so nothing is retained
    whatever the worksheet holds outside its rows, and comments and processing instructions are
    dropped rather than read as elements. Only populated cells carry events, so the cost follows
    the cells in the file and not the sheet's declared dimensions. A cell or row without a
    stored reference takes the position implied by its predecessor, as consumers read it.

    Each element counts only in the SpreadsheetML namespace and only where the schema puts it:
    the sheet data is the worksheet's own child, a row is the sheet data's, a cell is a row's,
    and a formula or cached value is a cell's. An extension list inherits the worksheet's
    default namespace, so SpreadsheetML nested in one cannot be told apart by name, and
    matching a depth alone let it pass for the structure standing at that depth: a nested
    `sheetData` ended tracking for the real rows that came after it, and a cell below anything
    else the sheet data carried was counted as one of the worksheet's own.

    No cell text is kept: whether the cached value holds any is all the diagnostic asks of it.
    A document type declaration is refused rather than parsed, since lxml expands internal
    entities for a parse target whatever the parser is told, and a worksheet has no use for
    a DTD.
    """

    def __init__(self) -> None:
        self.count = 0
        self.named_cells: list[str] = []
        self._depth = 0
        self._sheet_data_depth = -1
        self._row_depth = -1
        self._cell_depth = -1
        self._result_depth = -1
        self._row_num = 0
        self._column_idx = 0
        self._reference = ""
        self._cell_type = ""
        self._has_formula = False
        self._result_tag = ""
        self._result_has_text = False

    def doctype(self, name: str, pubid: str, system: str) -> None:
        raise ValueError("worksheet carries a document type declaration")

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self._depth += 1
        namespace, _, name = tag.rpartition("}")
        if namespace.lstrip("{") not in _SPREADSHEET_NAMESPACES:
            return
        if name == "sheetData" and self._depth == _SHEET_DATA_DEPTH:
            self._sheet_data_depth = self._depth
        elif self._sheet_data_depth < 0:
            return
        elif name == "row" and self._depth == self._sheet_data_depth + 1:
            spelling = attrib.get("r")
            self._row_num = _row_number(spelling) if spelling else self._row_num + 1
            self._column_idx = 0
            self._row_depth = self._depth
        elif name == "c" and self._depth == self._row_depth + 1:
            reference = attrib.get("r")
            if reference:
                self._column_idx = column_index_from_string(reference.rstrip("0123456789"))
            else:
                self._column_idx += 1
                reference = f"{get_column_letter(self._column_idx)}{self._row_num}"
            self._reference = reference
            self._cell_type = attrib.get("t") or ""
            self._cell_depth = self._depth
            self._has_formula = self._result_has_text = False
            self._result_tag = ""
        elif self._depth != self._cell_depth + 1:
            return
        elif name == "f":
            self._has_formula = True
        elif name in ("v", "is"):
            self._result_tag = name
            self._result_has_text = False
            self._result_depth = self._depth

    def data(self, text: str) -> None:
        if self._result_depth >= 0 and text:
            self._result_has_text = True

    def end(self, tag: str) -> None:
        namespace, _, name = tag.rpartition("}")
        if namespace.lstrip("{") in _SPREADSHEET_NAMESPACES:
            if name in ("v", "is") and self._depth == self._result_depth:
                self._result_depth = -1
            elif name == "c" and self._depth == self._cell_depth:
                self._cell_depth = -1
                if self._has_formula and not self._holds_a_saved_result():
                    self.count += 1
                    if len(self.named_cells) < _UNEVALUATED_FORMULA_CELLS_NAMED:
                        self.named_cells.append(self._reference)
            elif name == "row" and self._depth == self._row_depth:
                self._row_depth = -1
            elif name == "sheetData" and self._depth == self._sheet_data_depth:
                self._sheet_data_depth = -1
        self._depth -= 1

    def close(self) -> tuple[int, list[str]]:
        return self.count, self.named_cells

    def _holds_a_saved_result(self) -> bool:
        """True when the cell carries a cached value, blank results included.

        A writer that does not calculate omits the value or stores it empty, and such a cell
        reads as empty for want of a result. A result that is present but empty is only a
        cached one where an empty one is what the formula returned: in `<is>`, which holds an
        inline string itself, and in a `t="str"` cell's `<v>`, which holds a calculated string.
        A `t="s"` cell's `<v>` holds an index into the shared-string table, and an empty one
        indexes nothing, so the result is missing however the table reads -- including when the
        entry an index does name is itself the empty string, which is a saved result.
        """
        if not self._result_tag:
            return False
        if self._result_has_text or self._result_tag == "is":
            return True
        return self._cell_type == _CALCULATED_STRING_CELL_TYPE


def _row_number(spelling: str) -> int:
    """The row number a worksheet's `r` attribute spells, as the workbook reader reads it.

    openpyxl accepts an integer-valued float there, so a workbook that partitions cleanly must
    not be a workbook the diagnostic gives up on.
    """
    try:
        return int(spelling)
    except ValueError:
        value = float(spelling)
        if not value.is_integer():
            raise ValueError(f"{spelling} is not a valid row number")
        return int(value)


def _find_unevaluated_formula_cells(
    zip_file: zipfile.ZipFile, member_name: str
) -> tuple[int, list[str]]:
    """Count the worksheet's formula cells holding no saved result, naming the first few."""
    finder = _UnevaluatedFormulaCellFinder()
    parser = etree.XMLParser(target=finder)
    with zip_file.open(member_name) as stream:
        while chunk := stream.read(1 << 16):
            parser.feed(chunk)
    return parser.close()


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
        last_row_with_data = -1
        empty_rows_in_run, empty_rows_to_keep = 0, _LEADING_EMPTY_ROWS_KEPT
        for row in sheet.rows:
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
