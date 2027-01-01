from __future__ import annotations

import codecs
import collections
import contextlib
import csv
import errno
import io
import itertools
import os
import re
import shutil
import tempfile
from functools import cached_property, partial
from typing import IO, Any, Callable, Iterator, NoReturn, cast

import pandas as pd
from pandas.io.common import get_handle, infer_compression

from unstructured.chunking import add_chunking_strategy
from unstructured.common.html_table import HtmlTable
from unstructured.documents.elements import Element, ElementMetadata, Table
from unstructured.errors import UnprocessableEntityError
from unstructured.file_utils.encoding import detect_file_encoding
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.utils.config import env_config
from unstructured.telemetry import partition_runtime_telemetry
from unstructured.utils import is_temp_file_path

DETECTION_ORIGIN: str = "csv"
CSV_FIELD_LIMIT = 10 * 1048576  # 10MiB


@partition_runtime_telemetry("csv")
@apply_metadata(FileType.CSV)
@add_chunking_strategy
def partition_csv(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    encoding: str | None = None,
    include_header: bool = False,
    infer_table_structure: bool = True,
    **kwargs: Any,
) -> list[Element]:
    """Partitions Microsoft Excel Documents in .csv format into its document elements.

    Parameters
    ----------
    filename
        The OS opens this path through its filesystem API. Pandas receives only the open file
        handle. For example, "https://host/x.csv" is treated as a filesystem path. Compression
        is inferred from the filename, such as "x.csv.gz". To fetch an HTTP(S) document, pass
        its address as `url` to `partition()`.
    file
        A file-like object using "rb" mode --> open(filename, "rb"). Exactly one of `filename`
        and `file` must be provided. A stream whose `seekable()` query returns `False`, such as the
        read end of a pipe, is read once into a temporary file. A read of it that returns `None`
        because it would block raises `ValueError`, and a read that raises `BlockingIOError`
        propagates it.
    encoding
        The encoding used to decode the file. If omitted, detection is best-effort. Malformed
        UTF-8 may decode as a legacy encoding with a warning. Pass `encoding="utf-8"` for strict
        UTF-8 decoding.
    include_header
        Determines whether or not header info info is included in text and medatada.text_as_html.
    infer_table_structure
        If True, any Table elements that are extracted will also have a metadata field
        named "text_as_html" where the table's text content is rendered into an html string.
        I.e., rows and cells are preserved.
        Whether True or False, the "text" field is always present in any Table element
        and is the text content of the table (no structure).
    """
    exactly_one(filename=filename, file=file)

    ctx = _CsvPartitioningContext.load(file_path=filename, file=file, include_header=include_header)

    csv.field_size_limit(CSV_FIELD_LIMIT)
    try:
        # CSV historically treated an empty encoding string as a request for prefix detection.
        if encoding == "":
            with ctx.open() as file:
                encoding = detect_delimited_text_encoding(file) or "utf-8"
        dataframe = read_delimited_table(
            ctx.open,
            delimiter=ctx.sniff_delimiter,
            header=ctx.header,
            encoding=encoding,
            skip_sep_line=True,
        )
    finally:
        # -- close the copy made of a `file` that cannot seek, when there is one --
        ctx.close()

    if not len(dataframe.columns):
        # -- an empty file holds no table --
        return []

    html_table = HtmlTable.from_html_text(dataframe_to_html(dataframe, header=include_header))

    metadata = ElementMetadata(
        filename=filename,
        last_modified=ctx.last_modified,
        text_as_html=html_table.html if infer_table_structure else None,
    )

    # -- a CSV file becomes a single `Table` element --
    return [Table(text=html_table.text, metadata=metadata, detection_origin=DETECTION_ORIGIN)]


@contextlib.contextmanager
def open_file_path(file_path: str) -> Iterator[IO[bytes]]:
    """Open the file at `file_path` for reading bytes, decompressed as its name implies.

    `file_path` is opened through the OS filesystem API. Pandas would fetch a string such as
    "https://host/x.csv" or "s3://bucket/x.csv" itself, once for each read and without the checks
    `partition(url=...)` applies to a fetch, so Pandas only gets the file this opens. A file that
    does not exist raises `FileNotFoundError`, whatever its name looks like. Like
    `pd.read_csv(filename)`, a leading "~" is expanded and a file named e.g. "x.csv.gz" is read
    decompressed.
    """
    path = os.path.expanduser(os.fspath(file_path))
    try:
        file = open(path, "rb")  # noqa: SIM115 - managed below to isolate errors from open()
    except FileNotFoundError as exc:
        if not _URL_PREFIX.match(path):
            raise
        raise FileNotFoundError(
            errno.ENOENT,
            "No such local file; `filename` is a local file path. To partition a remote"
            " document, pass its HTTP(S) address as `url` to `partition()`, or download it first",
            path,
        ) from exc
    with (
        file,
        get_handle(
            file, "rb", compression=infer_compression(path, "infer"), is_text=False
        ) as handles,
    ):
        yield cast(IO[bytes], handles.handle)


# -- a scheme followed by "://", as in "https://host/x.csv"; a Windows drive letter, as in
# -- "C:\\dir\\x.csv", does not match --
_URL_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def dataframe_to_html(dataframe: pd.DataFrame, *, header: bool) -> str:
    """HTML table of `dataframe` with the text of each cell as read and empty cells left empty.

    By default `DataFrame.to_html()` writes a line break or tab inside a cell as its escape
    sequence, so a quoted multi-line CSV field comes out as the literal text `line1\\nline2`.
    A formatter for each column makes Pandas write the cell text itself, still HTML-escaped.
    """
    formatters = {
        col: (lambda value: "" if pd.isna(value) else str(value)) for col in dataframe.columns
    }
    return dataframe.to_html(index=False, header=header, na_rep="", formatters=formatters)  # pyright: ignore


def read_delimited_table(
    open_source: Callable[[], contextlib.AbstractContextManager[IO[bytes]]],
    *,
    delimiter: str | Callable[[str | None], str | None],
    header: int | None,
    encoding: str | None,
    skip_sep_line: bool = False,
) -> pd.DataFrame:
    """Check and read a table, with one full-source detection retry for an inferred encoding.

    Each call to `open_source` starts at the same position in the decompressed input. A first line
    like "sep=;" is left out of the table when `skip_sep_line` is True.
    """

    def read(codec: str | None) -> pd.DataFrame:
        sep = delimiter(codec) if callable(delimiter) else delimiter
        count_cells = partial(
            check_cell_count,
            delimiter=sep,
            encoding=codec,
            header=header == 0,
            skip_sep_line=skip_sep_line,
        )
        # -- the limit is applied first, so a file over it is not read to its end --
        with open_source() as file:
            n_columns = count_cells(file)
        with open_source() as file:
            skip_initial_space = _quoted_cells_follow_spaces(
                file, sep, codec, skip_sep_line=skip_sep_line
            )
        if skip_initial_space:
            with open_source() as file:
                n_columns = count_cells(file, skip_initial_space=True)
        with open_source() as file:
            return read_delimited_text(
                file,
                sep=sep,
                header=header,
                encoding=codec,
                n_columns=n_columns,
                skip_sep_line=skip_sep_line,
                skip_initial_space=skip_initial_space,
            )

    codec = encoding
    if codec is None:
        with open_source() as file:
            codec = detect_delimited_text_encoding(file)
    try:
        return read(codec)
    except UnicodeDecodeError:
        if encoding is not None:
            raise

    # Pass bytes so detection uses the source's logical start, including an offset in a stream.
    with open_source() as file, io.BytesIO() as contents:
        shutil.copyfileobj(file, contents, length=_CSV_CHUNK_CHARS)
        codec = detect_file_encoding(file=contents.getvalue())[0]
    return read(codec)


def read_delimited_text(
    file: IO[bytes],
    *,
    sep: str | None,
    header: int | None,
    encoding: str | None,
    n_columns: int | None = None,
    skip_sep_line: bool = False,
    skip_initial_space: bool = False,
) -> pd.DataFrame:
    """Read delimited text from `file` into a data-frame, with each lone "\r" made a "\n".

    Pandas 2.x's C tokenizer mishandles a lone "\r" line ending followed by a whitespace-only line
    while skipping blank lines: it emits 2^18 empty rows for each, so a few bytes become millions
    of rows inside `pd.read_csv()`, before any limit can be checked. Pandas therefore reads the
    file through `_LoneCarriageReturnReader`, which streams it with each "\r" not followed by "\n"
    converted to "\n". "\r\n" is left alone, so text inside quoted fields of a "\r\n" file is
    unchanged.

    When `sep` is `None`, the reader and `check_cell_count()` sniff the same sample. If the first
    nonblank line starts a quoted cell that spans lines, both peek past it for a separator.

    `n_columns` supplies the width when a record is wider than the first. Pandas sizes the
    table from its first record (or header): it fails on a later, wider record, and when data rows
    are wider than the header it silently makes their first fields the row index. Given the width,
    every record is read whole and a shorter one is padded with empty cells. A header is then the
    first row, labeled the way Pandas labels a header row, and a repeated label is restored as
    written the same way `_restore_repeated_header_labels()` restores it.

    With `skip_initial_space`, spaces at the start of a cell are skipped, so the quotes in
    `1, "Doe, Jane"` hold one cell. `check_cell_count()` must be given the same value.
    """
    reader = _LoneCarriageReturnReader(file, encoding, skip_sep_line=skip_sep_line)
    # -- each cell is read as the text the file holds: by default Pandas empties a cell that says
    # -- "N/A", "NULL" or "None", turns a column of whole numbers with one empty cell into floats
    # -- (12 reads "12.0") and drops the leading zeros of a code such as "007" --
    cells_as_written: dict[str, Any] = {
        "dtype": str,
        "keep_default_na": False,
        "skipinitialspace": skip_initial_space,
    }
    # -- the first non-blank line is peeked once for the sniff, the way it always has been: the
    # -- sample the sniff joins is a whole record of any size, so it is passed as a temporary
    # -- rather than held through the read. A repeated header label is restored from the first
    # -- line the read itself would not skip --
    first_line = ""
    try:
        if sep is None:
            sep = reader.sniff_delimiter()
            # -- the C engine does not sniff, so keep the Python engine this path has always used --
            cells_as_written["engine"] = "python"
        if header == 0:
            # -- on a sniffed read, a line the sniff skipped can hold the header record, so the
            # -- header line is peeked with the delimiter, now that it is known --
            first_line = _peek_header_line(reader, sep)
        if n_columns is None:
            dataframe = pd.read_csv(reader, sep=sep, header=header, **cells_as_written)
        else:
            # Read the header as data too, so Pandas keeps the first data row and all its cells.
            dataframe = pd.read_csv(
                reader, sep=sep, header=None, names=range(n_columns), **cells_as_written
            )
    except pd.errors.EmptyDataError:
        # -- an empty file, or one of only blank lines, has no columns; the partitioners turn that
        # -- into no elements, the same as partitioning an empty text, markdown or HTML file --
        return pd.DataFrame()

    # -- the Python engine pads a short record with `None`, which `to_html()` writes as "None" --
    dataframe = dataframe.fillna("")
    if n_columns is None:
        return _restore_repeated_header_labels(
            dataframe,
            first_line=first_line,
            sep=sep,
            header=header,
            skip_initial_space=skip_initial_space,
        )

    if header is None:
        return dataframe
    header_cells = dataframe.iloc[0].tolist()
    labels = _header_labels(header_cells, sep)
    fields = _repeated_header_fields(first_line, sep, skip_initial_space)
    if fields is not None and _is_header_record(fields, header_cells):
        labels = [cell if cell != "" else label for cell, label in zip(header_cells, labels)]
    return dataframe.iloc[1:].set_axis(labels, axis=1)


def _restore_repeated_header_labels(
    dataframe: pd.DataFrame,
    *,
    first_line: str,
    sep: str,
    header: int | None,
    skip_initial_space: bool,
) -> pd.DataFrame:
    """Give `dataframe` the header labels the file holds where Pandas has renamed a repeated one.

    Pandas makes a repeated label unique as it reads the header record, writing "name.1" for a
    second "name". When a genuine "name.1" label is also present, Pandas names the repeated
    "name" column "name.2". Each label the file holds is restored to its column; an empty
    header cell keeps the "Unnamed: n" label Pandas gives it, which is what `partition_csv()`
    and `partition_tsv()` have always emitted.

    The header record is the one `_repeated_header_fields()` reads from `first_line`.
    """
    if header != 0:
        return dataframe
    fields = _repeated_header_fields(first_line, sep, skip_initial_space)
    if fields is None or len(fields) != len(dataframe.columns):
        return dataframe
    dataframe.columns = [
        field if field != "" else label for field, label in zip(fields, dataframe.columns)
    ]
    return dataframe


def _repeated_header_fields(
    first_line: str, sep: str, skip_initial_space: bool
) -> list[str] | None:
    """The fields of the header record in `first_line` when a label repeats in it, else `None`.

    `first_line` is the first line the read itself would not skip, peeked by
    `_peek_header_line()`. There are no fields to restore when that line does not hold a whole
    record, or when the peek gave up and returned "". The record is split by
    `_split_header_record()`, which does not consult the csv module's process-wide field-size
    limit, so the labels do not depend on what an earlier partition set it to.
    """
    if len(sep) != 1 or not first_line:
        return None
    if not _record_is_complete(first_line, sep, skip_initial_space):
        return None
    fields = _split_header_record(first_line, sep, skip_initial_space)
    labels = [field for field in fields if field != ""]
    if len(labels) == len(set(labels)):
        return None
    return fields


def _is_header_record(fields: list[str], header_cells: list[str]) -> bool:
    """Whether `fields`, split from the peeked header line, are the record read as the header.

    `header_cells` is the first row of a read given the table's width, so it holds the header
    record padded with empty cells to that width. Labels are restored from the peeked line only
    when its fields are exactly that record, so a line the read skipped, or read differently,
    never relabels the columns.
    """
    n_fields = len(fields)
    return header_cells[:n_fields] == fields and not any(header_cells[n_fields:])


# -- the most chunks a header peek fills looking for the header line, bounding what it retains
# -- in memory to about a mebibyte of the file whatever the blank prefix ahead of that line --
_HEADER_PEEK_MAX_CHUNKS = 16


def _peek_header_line(reader: _LoneCarriageReturnReader, delimiter: str) -> str:
    """The first line the delimited read itself would not skip, or "" if it is too far in to peek.

    The blank lines a read skips are only those that hold no delimiter, no quote and nothing
    but spaces and tabs, so a line of only tabs ahead of a tab-delimited header is that header
    record of empty cells, not a blank line, and is the line returned. On a sniffed read, whose
    Python engine skips more kinds of line than that, the lines they differ over are skipped
    here rather than read, so the labels are left alone instead of read from a skipped line.

    The peek gives up (returning "", leaving what it read queued) once finding the line would
    take more than `_HEADER_PEEK_MAX_CHUNKS` chunks, so the file is not held in memory whole to
    restore a label; a header behind a longer blank prefix keeps the labels Pandas wrote.
    """
    return reader.peek_first_non_blank_line(
        line_is_blank=partial(_is_skippable_blank_line, delimiter=delimiter),
        max_peek_chunks=_HEADER_PEEK_MAX_CHUNKS,
    )


def _is_skippable_blank_line(line: str, *, delimiter: str) -> bool:
    """Whether the delimited read skips `line` as a blank line ahead of the header record.

    A line is skipped only when it holds no delimiter and no quote and nothing but spaces and
    tabs: a line of only tabs is a record of empty tab-separated cells, and a quoted cell of
    only whitespace is a record the read keeps, so neither may be skipped here.
    """
    return delimiter not in line and '"' not in line and not line.strip(" \t\n\r")


def _record_is_complete(line: str, sep: str, skip_initial_space: bool = False) -> bool:
    """Whether `line` holds a whole delimited record, with no quoted field left open in it.

    A quoted header cell holding a line break spans physical lines, so the first line alone
    does not hold the whole record. A line without a terminator is returned by the header
    peek only at EOF, where a pending quote closes its field. The bounded peek returns an
    empty string instead of a partial line if it exhausts its budget.
    """
    in_quotes = quote_pending = False
    at_field_start = True
    for char in line:
        if in_quotes:
            if quote_pending:
                quote_pending = False
                if char == '"':
                    continue  # -- `""` inside a quoted field is a literal quote --
                in_quotes = False  # -- the quote closed the field; `char` follows it --
            elif char == '"':
                quote_pending = True
                continue
            else:
                continue
        if skip_initial_space and at_field_start and char == " ":
            continue
        if at_field_start and char == '"':
            in_quotes, at_field_start = True, False
        elif char == sep:
            at_field_start = True
        else:
            at_field_start = False
    return not in_quotes or quote_pending


def _split_header_record(line: str, sep: str, skip_initial_space: bool = False) -> list[str]:
    """The fields of `line`, split the way the csv module would split them, without its limit.

    The record is whole within the line, as `_record_is_complete()` has checked, so no field
    spans lines and the only line ending is the one the line ends with, which is not field text.
    A field is opened by a quote only at its start, a pair of quotes inside a quoted field is one
    literal quote, and a character after the quote closing a field is literal text of it. With
    `skip_initial_space`, spaces at the start of a field are skipped.

    Splitting the record here rather than through the csv module keeps the restored labels the
    same whatever the process-wide field-size limit happens to be: `csv.reader` raises on a
    field past that limit, `partition_csv()` raises the limit to 10 MiB while `partition_tsv()`
    leaves it as it stood, so the labels of a file whose Pandas read succeeded would otherwise
    depend on whether a CSV was partitioned first in the process.
    """
    if line.endswith("\n"):
        line = line[:-1]
    if line.endswith("\r"):
        line = line[:-1]
    if not line:
        return []
    fields: list[str] = []
    field: list[str] = []
    in_quotes = False
    quote_pending = False  # -- the char before was a quote inside a quoted field --
    at_field_start = True
    for char in line:
        if in_quotes:
            if quote_pending:
                quote_pending = False
                if char == '"':
                    field.append('"')  # -- `""` inside a quoted field is one literal quote --
                    continue
                in_quotes = False  # -- the quote closed the field; `char` follows it --
            elif char == '"':
                quote_pending = True
                continue
            else:
                field.append(char)
                continue
        if skip_initial_space and at_field_start and char == " ":
            continue
        if at_field_start and char == '"':
            in_quotes, at_field_start = True, False
            continue
        if char == sep:
            fields.append("".join(field))
            field = []
            at_field_start = True
            continue
        field.append(char)  # -- a quote outside a quoted field is literal text --
        at_field_start = False
    fields.append("".join(field))
    return fields


def _header_labels(cells: list[str], sep: str) -> list[str]:
    """The column labels Pandas reads from a header row of `cells`.

    Pandas labels an empty header cell "Unnamed: <i>" and makes a repeated label unique with a
    ".1", ".2" suffix. The row is written out as one line of delimited text for Pandas to read, so
    the labels match those of reading the file with `header=0`. A column the header row has no
    cell over is labeled like an empty header cell.

    The line is the header record itself, so it is read even when it is blank: a header of one
    cell of only spaces is written as a line of only spaces, which Pandas would otherwise skip.
    """
    line = io.StringIO()
    csv.writer(line, delimiter=sep, lineterminator="\n").writerow(cells)
    line.seek(0)
    columns = pd.read_csv(
        line,
        sep=sep,
        header=0,
        nrows=0,
        dtype=str,
        keep_default_na=False,
        skip_blank_lines=False,
    )
    return [str(label) for label in columns.columns]


def _quoted_cells_follow_spaces(
    file: IO[bytes], delimiter: str | None, encoding: str | None, *, skip_sep_line: bool = False
) -> bool:
    """Whether `file` writes quoted cells after spaces, as in `1, "Doe, Jane"`.

    True when at least one quote follows the spaces at the start of a cell and each such quote is
    closed on its own line, at the end of the cell. A quote that is not, or that is alone in its
    cell like a ditto mark, is text, and taking it for an opening quote could join cells or rows
    that are separate. One such quote, or a quote still open at the end of the file, makes the
    answer False. Spaces may follow the closing quote only when `delimiter` is given: without one
    the file is read with Pandas' Python engine, which raises on them.
    """
    reader = _LoneCarriageReturnReader(
        file, encoding, errors="replace", skip_sep_line=skip_sep_line
    )
    python_engine = delimiter is None
    if delimiter is None:
        delimiter = reader.sniff_delimiter()
    not_space = re.compile("[^ ]")
    found = False
    in_quotes = quote_pending = False
    at_field_start, after_spaces = True, False
    opening = False  # -- a quote after spaces has opened a cell with no text yet --
    must_end = False  # -- a cell quoted after spaces has closed, so no text may follow --

    for chunk in map(_normalize_line_endings, reader.iter_chunks()):
        i, n = 0, len(chunk)
        while i < n:
            if quote_pending:
                quote_pending = False
                if chunk[i] == '"':  # -- `""` is a literal quote --
                    i += 1
                    continue
                in_quotes, must_end = False, after_spaces
            if opening:
                match = not_space.search(chunk, i)
                if match is None:
                    break
                if match[0] == delimiter:  # -- the quote is alone in its cell --
                    return False
                opening = False
            if in_quotes:
                quote = chunk.find('"', i)
                if after_spaces and chunk.find("\n", i, n if quote < 0 else quote) >= 0:
                    return False
                if quote < 0:
                    break
                quote_pending, i = True, quote + 1
                continue
            if must_end:
                if python_engine and chunk[i] == " ":
                    return False
                match = not_space.search(chunk, i)
                if match is None:
                    break
                if match[0] not in (delimiter, "\n"):
                    return False
                must_end, i = False, match.start()

            quote = chunk.find('"', i)
            unquoted = chunk[i:] if quote < 0 else chunk[i:quote]
            if text := unquoted.rstrip(" "):
                at_field_start, after_spaces = text[-1] in (delimiter, "\n"), False
            after_spaces = after_spaces or len(text) < len(unquoted)
            if quote < 0:
                break
            if at_field_start:
                in_quotes, opening = True, after_spaces
                found = found or after_spaces
            at_field_start, i = False, quote + 1

    # -- a quote ending the file closes its cell --
    return found and (quote_pending or not in_quotes)


def check_cell_count(
    file: IO[bytes],
    delimiter: str | None,
    encoding: str | None,
    *,
    header: bool = False,
    skip_sep_line: bool = False,
    skip_initial_space: bool = False,
) -> int | None:
    """Return the required width override when a later record is wider than the first.

    Raises `UnprocessableEntityError` when `file` would span more than `CSV_MAX_CELLS` cells.

    `read_delimited_text()` gives Pandas this width as the column names, so every record is padded
    out to the widest one, and a record wider than the first is read whole rather than failing in
    Pandas or having its first fields made the row index. A tiny file with one long run of
    delimiters can therefore span millions of cells. The span is measured here before Pandas
    allocates anything, reading `file` in fixed-size chunks from its current position, with each
    line ending counted as one "\n", and the scan stops as soon as the limit is passed:

    - columns are the fields of the widest record, each counted with Pandas' quoting rules without
      building the fields;
    - newlines outside quoted fields end records. As before, blank lines after the initial
      records can contribute to the row bound.

    When the first record already spans the table, return `None` to keep the normal Pandas read.

    This is a conservative estimate of the cells Pandas will build, not a bound on memory or bytes
    read: blank lines held while sniffing, or a stream spooled because it cannot seek, still take
    space in proportion to the input.
    """
    max_cells = env_config.CSV_MAX_CELLS

    def raise_limit_exceeded(n_rows: int, n_cols: int) -> NoReturn:
        raise UnprocessableEntityError(
            f"File exceeds the maximum of {max_cells:,} table cells (CSV_MAX_CELLS): it spans"
            f" at least {n_rows:,} rows x {n_cols:,} columns."
        )

    # -- with no delimiter given, `read_delimited_text()` sniffs one and uses Pandas' Python
    # -- engine, which skips more kinds of blank line --
    python_engine = delimiter is None
    reader = _LoneCarriageReturnReader(
        file, encoding, errors="replace", skip_sep_line=skip_sep_line
    )
    if delimiter is None:
        delimiter = reader.sniff_delimiter()
    chunks = (_normalize_line_endings(chunk) for chunk in reader.iter_chunks())

    first_width, chunks = _first_record_width(
        chunks, delimiter, python_engine, max_cells, raise_limit_exceeded, skip_initial_space
    )
    if not first_width:
        return None

    n_rows, n_cols = 1, first_width
    if header:
        # Keep the header path's allowance for blank lines ahead of the first two data records.
        for _ in range(2):
            width, chunks = _first_record_width(
                chunks,
                delimiter,
                python_engine,
                max_cells,
                raise_limit_exceeded,
                skip_initial_space,
            )
            if not width:
                return n_cols if n_cols > first_width else None
            n_rows, n_cols = n_rows + 1, max(n_cols, width)
            if n_rows * n_cols > max_cells:
                raise_limit_exceeded(n_rows, n_cols)

    widths = _RecordWidths(delimiter, skip_initial_space)
    for chunk in chunks:
        if not chunk:
            continue
        n_cols = max(n_cols, widths.feed(chunk))
        rows = n_rows + widths.row_count
        if rows * n_cols > max_cells:
            raise_limit_exceeded(rows, n_cols)

    return n_cols if n_cols > first_width else None


# -- the delimiter of a file with no usable one, which is then read as one column. It is the ASCII
# -- "unit separator", so a file that does contain it is split on it, the same way by both
# -- `check_cell_count()` and Pandas --
_ONE_COLUMN_DELIMITER = "\x1f"

_CSV_CHUNK_CHARS = 1 << 16
# -- bytes sampled to detect the encoding of a CSV file that is not UTF-8 --
_ENCODING_SAMPLE_BYTES = 1024 * 1024


def detect_delimited_text_encoding(file: IO[bytes]) -> str | None:
    """The encoding of a CSV or TSV `file` read from its current position, `None` for UTF-8.

    At most `_ENCODING_SAMPLE_BYTES` are read, so the work before the cell-count check stays
    bounded however large (or compressed) the file is. A sample that is valid UTF-8 means UTF-8,
    as before. Any other sample is decoded by `detect_file_encoding()`, as `partition_text()`
    detects encodings, so a file saved in a legacy code page such as cp949 or cp1252, or in UTF-16
    with a byte-order mark, is read instead of failing with `UnicodeDecodeError`. Unless the
    sample reaches the end of the file, a character cut off at its end is not an error.
    """
    sample = bytearray()
    at_eof = False
    while len(sample) < _ENCODING_SAMPLE_BYTES:
        chunk = file.read(min(_CSV_CHUNK_CHARS, _ENCODING_SAMPLE_BYTES - len(sample)))
        if not chunk:
            at_eof = True
            break
        sample += chunk
    data = bytes(sample)
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data, final=at_eof)
        return None
    except UnicodeDecodeError:
        pass
    encoding, _ = detect_file_encoding(file=data, final=at_eof)
    return encoding


class _LoneCarriageReturnReader(io.TextIOBase):
    """Text stream of `file`, decoded in chunks, with each "\r" not followed by "\n" made a "\n".

    A "\r" ending a chunk is held back until the next chunk shows whether it starts a "\r\n". The
    file is read in chunks: decoded chunks wait in a queue until they are read, and the lines
    `.peek_first_non_blank_line()` looks past stay queued after it returns. A peek given a chunk
    budget gives up past it rather than queue more, so a bounded peek holds no more of the file
    than that budget, however long the blank lines ahead of the line it looks for.

    Each character is copied a bounded number of times however the text is read, so reading is
    linear in the size of the file; `._chars_copied` counts the copies.

    With `skip_sep_line`, a first line like "sep=;" is dropped from the text.
    """

    def __init__(
        self,
        file: IO[bytes],
        encoding: str | None,
        *,
        errors: str = "strict",
        skip_sep_line: bool = False,
    ):
        self._file = file
        self._decoder = codecs.getincrementaldecoder(_python_encoding(encoding))(errors=errors)
        self._chunks: collections.deque[str] = collections.deque()
        self._offset = 0  # -- read position in the first queued chunk --
        self._held_cr = False
        self._at_start = True
        self._skip_sep_line = skip_sep_line
        self._eof = False
        self._chars_copied = 0

    def sniff_delimiter(self) -> str:
        sample = self.peek_first_non_blank_line(for_sniffing=True)
        return _sniff_delimiter(_normalize_line_endings(sample))

    def peek_first_non_blank_line(
        self,
        *,
        line_is_blank: Callable[[str], bool] | None = None,
        max_peek_chunks: int | None = None,
        for_sniffing: bool = False,
    ) -> str:
        """The first line that is not blank, or "" if there is none, without consuming it.

        A line counts as blank according to `line_is_blank`, by default when it is empty or
        holds only whitespace. The peek gives up once reading on would take it past
        `max_peek_chunks` new fills or that many chunks' worth of inspected characters,
        including text already queued by an earlier peek. It checks before slicing the text
        and returns "", leaving queued input unchanged, when either budget is exceeded.
        """

        class _TooFarToPeek(Exception):
            """Raised internally when a bounded peek reads more chunks than it may."""

        is_blank = line_is_blank or _is_blank_whitespace
        n_filled = n_peeked = 0

        def append_segment(parts: list[str], chunk: str, start: int, end: int) -> None:
            """Charge queued text to the peek budget before slicing or retaining it."""
            nonlocal n_peeked
            n_peeked += end - start
            if max_peek_chunks is not None and n_peeked > max_peek_chunks * _CSV_CHUNK_CHARS:
                raise _TooFarToPeek
            parts.append(self._slice(chunk, start, end))

        def fill() -> bool:
            """`self._fill()`, counting the fills and failing the peek past its chunk budget."""
            nonlocal n_filled
            if not self._fill():
                return False
            n_filled += 1
            if max_peek_chunks is not None and n_filled > max_peek_chunks:
                raise _TooFarToPeek
            return True

        try:
            line_parts: list[str] = []  # -- the current line, kept only until it proves blank --
            idx, start = 0, self._offset
            while True:
                if idx == len(self._chunks):
                    if not fill():
                        line = self._join(line_parts)
                        return "" if is_blank(line) else line
                    continue
                chunk = self._chunks[idx]
                end = chunk.find("\n", start) + 1 or len(chunk)
                append_segment(line_parts, chunk, start, end)
                if not is_blank(line_parts[-1]):
                    # -- not blank; complete the line, then return it --
                    while not line_parts[-1].endswith("\n"):
                        idx, start = idx + 1, 0
                        # -- a fill can queue nothing, e.g. a chunk of only a held-back "\r" --
                        while idx == len(self._chunks):
                            if not fill():
                                return self._join(line_parts)
                        chunk = self._chunks[idx]
                        end = chunk.find("\n") + 1 or len(chunk)
                        append_segment(line_parts, chunk, 0, end)
                    line = self._join(line_parts)
                    if (
                        for_sniffing
                        and line.startswith('"')
                        and not _record_is_complete(line, _ONE_COLUMN_DELIMITER)
                    ):
                        return self._multiline_sniff_sample(line, idx, end)
                    return line
                if line_parts[-1].endswith("\n"):
                    line_parts = []
                if end == len(chunk):
                    idx, start = idx + 1, 0
                else:
                    start = end
        except _TooFarToPeek:
            return ""

    def _multiline_sniff_sample(self, line: str, idx: int, start: int) -> str:
        """Look past an open first cell for a separator on its closing line.

        Keep at most another 65,536 characters after the first physical line. All chunks
        stay queued for the real read. Masking folds a multiline quoted cell onto one line.
        """
        parts = [line]
        remaining = 64 * 1024
        while remaining:
            if idx == len(self._chunks):
                if not self._fill():
                    break
                continue
            chunk = self._chunks[idx]
            part = chunk[start : start + remaining]
            parts.append(part)
            remaining -= len(part)
            idx, start = idx + 1, 0
        return _delimiter_sample("".join(parts)).partition("\n")[0]

    def iter_chunks(self) -> Iterator[str]:
        """Consume queued and subsequent decoded chunks with CRLF pairs kept together."""
        while self._chunks or self._fill():
            if self._chunks:
                chunk = self._chunks.popleft()
                start, self._offset = self._offset, 0
                yield self._slice(chunk, start, len(chunk))

    def read(self, size: int | None = -1) -> str:
        parts: list[str] = []
        remaining = -1 if size is None or size < 0 else size
        while remaining != 0 and (self._chunks or self._fill()):
            if not self._chunks:
                continue
            chunk = self._chunks[0]
            end = len(chunk) if remaining < 0 else min(len(chunk), self._offset + remaining)
            parts.append(self._slice(chunk, self._offset, end))
            if remaining > 0:
                remaining -= end - self._offset
            self._advance(end)
        return self._join(parts)

    def readline(self, size: int | None = -1) -> str:
        parts: list[str] = []
        remaining = -1 if size is None or size < 0 else size
        while remaining != 0 and (self._chunks or self._fill()):
            if not self._chunks:
                continue
            chunk = self._chunks[0]
            end = chunk.find("\n", self._offset) + 1 or len(chunk)
            if remaining > 0:
                end = min(end, self._offset + remaining)
                remaining -= end - self._offset
            parts.append(self._slice(chunk, self._offset, end))
            self._advance(end)
            if parts[-1].endswith("\n"):
                break
        return self._join(parts)

    def readable(self) -> bool:
        return True

    def _advance(self, end: int) -> None:
        """Move the read position to `end` in the first queued chunk, dropping it once read."""
        if end == len(self._chunks[0]):
            self._chunks.popleft()
            self._offset = 0
        else:
            self._offset = end

    def _fill(self) -> bool:
        """Queue the next decoded chunk; False when the file is exhausted."""
        if self._eof:
            return False
        chunk = self._file.read(_CSV_CHUNK_CHARS)
        text = self._decoder.decode(chunk, final=not chunk)
        if self._at_start:
            text, self._at_start = _strip_leading_bom(text)
            if self._skip_sep_line:
                # -- a short first read can end partway through a "sep=;" line --
                while chunk and len(text) < _SEP_LINE_MAX_CHARS:
                    chunk = self._file.read(_CSV_CHUNK_CHARS)
                    text += self._decoder.decode(chunk, final=not chunk)
                    text, self._at_start = _strip_leading_bom(text)
                self._skip_sep_line = False
                if sep_line := _SEP_LINE.match(text):
                    # -- the line can be put ahead of a file that starts with a byte-order mark --
                    text, self._at_start = _strip_leading_bom(text[sep_line.end() :])
        if self._held_cr:
            text = "\r" + text
            self._held_cr = False
        if not chunk:
            self._eof = True
        elif text.endswith("\r"):
            text, self._held_cr = text[:-1], True
        if text:
            self._chunks.append(_LONE_CARRIAGE_RETURN.sub("\n", text))
        return True

    def _join(self, parts: list[str]) -> str:
        if len(parts) == 1:
            return parts[0]
        self._chars_copied += sum(map(len, parts))
        return "".join(parts)

    def _slice(self, chunk: str, start: int, end: int) -> str:
        if start == 0 and end == len(chunk):
            return chunk
        self._chars_copied += end - start
        return chunk[start:end]


_LONE_CARRIAGE_RETURN = re.compile("\r(?!\n)")

# The line Excel reads the delimiter from, like "sep=;", when it is the first one in the file. It is
# not data, and Excel does not show it. Excel quotes the line when it saves such a file with another
# delimiter. A letter, a digit or a space is not taken for a delimiter, so "sep=1" stays data.
_SEP_LINE = re.compile(r'(?P<quote>"?)sep=(?P<delimiter>[^\w\s"]|\t)(?P=quote)(?:\r\n?|\n)', re.I)
_SEP_LINE_MAX_CHARS = len('"sep=;"\r\n')


def _is_blank_whitespace(line: str) -> bool:
    """Whether `line` is empty or holds only whitespace characters."""
    return not line or line.isspace()


def _python_encoding(encoding: str | None) -> str:
    """The codec to decode with: `encoding`, or UTF-8, dropping a UTF-8 byte-order mark as Pandas
    does."""
    encoding = encoding or "utf-8"
    return "utf-8-sig" if codecs.lookup(encoding).name == "utf-8" else encoding


def _strip_leading_bom(text: str) -> tuple[str, bool]:
    """`text` without leading byte-order marks, and whether the start of the file is still ahead.

    Pandas drops a byte-order mark from the start of the text it is given, so every leading one is
    dropped before Pandas or the scan sees the text, leaving none for Pandas to drop differently.
    """
    text = text.lstrip("\ufeff")
    return text, not text


def _normalize_line_endings(text: str) -> str:
    """`text` with each "\r\n" and "\r" line ending replaced by "\n".

    Applied chunk by chunk, a "\r\n" split across chunks becomes two line endings, which only adds
    a blank line.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


_CSV_DELIMITERS = ",;|"
_SNIFFED_DELIMITERS = _CSV_DELIMITERS + "\t"

# A quote opens a field at the start of a record or after a possible delimiter. Doubled quotes
# stay inside the field. A sample can end partway through a quoted field that spans lines. After
# spaces, a quote opens a field only when it is not alone in it and closes it on the same line.
_DELIMITER_CLASS = re.escape(_SNIFFED_DELIMITERS)
_QUOTED_SAMPLE_FIELD = re.compile(
    rf"(?<![^{_DELIMITER_CLASS}\r\n])"
    r'(?:"[^"]*(?:""[^"]*)*("|\Z)'
    rf'|( +)"(?! *[{_DELIMITER_CLASS}])[^"\r\n]*(?:""[^"\r\n]*)*"'
    rf"(?= *(?:[{_DELIMITER_CLASS}\r\n]|\Z)))"
)


def _delimiter_sample(text: str) -> str:
    """Hide quoted cell contents from Sniffer's character-frequency heuristic."""
    text = text.lstrip("\ufeff")

    def masked(match: re.Match[str]) -> str:
        return f'{match[2]}"x"' if match[2] else f'"x{match[1]}'

    return _QUOTED_SAMPLE_FIELD.sub(masked, text) if '"' in text else text


# -- a cell holding one number, such as "2", "1,5" or "$1,234", or no text at all --
_NUMBER_CELL = re.compile(
    r"[^\w,]*(?:"
    r"(?:\d+(?:[.,]\d+)?"
    r"|\d{1,3}(?:\.\d{3})+(?:,\d+)?"  # -- "1.234,56" --
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"  # -- "1,234.56" --
    r"|\d{1,3}(?:\s\d{3})+(?:[.,]\d+)?)"  # -- "1 234,56" --
    r"[^\w.,]*)?"
)
# -- a comma with no space after it that is not between two digits --
_SEPARATING_COMMA = re.compile(r",(?![\s\d])|(?<!\d),(?!\s)")
_LETTER_OR_SPACE = re.compile(r"[^\W\d_]|\s")
# -- a sample is about 64 KB, but its first line is kept whole however long it is --
_NUMBER_CHECK_MAX_CHARS = 128 * 1024


def _holds_several_fields(cell: str) -> bool:
    """Whether the commas in `cell` separate fields, as in "7,Alice", "7,8,9" or "7,2026-01-02".

    In text, a comma has a space after it or is part of a number, as in "Doe, Jane" or "2,5 kg".
    """
    cell = cell.strip()
    if "," not in cell or _NUMBER_CELL.fullmatch(cell):
        return False
    return bool(_SEPARATING_COMMA.search(cell)) or not _LETTER_OR_SPACE.search(cell)


def _delimiter_beside_numbers(sample: str) -> str | None:
    """The delimiter in `sample` when its commas belong to numbers, as in "A;1,5", else `None`.

    `csv.Sniffer` prefers a comma to a delimiter that is as regular, and the comma of a number is
    on every row that holds one. The delimiter found here is on every line equally often and has a
    column of numbers beside it, some with a comma. The first line can be a header, so the column
    is looked for below it. One line alone does not show which of the two is the delimiter, and
    commas that separate fields in another column show that the comma is.

    A sample far longer than usual is not looked at. This runs before the cell-count check, and
    splitting a very long line would build all its cells.
    """
    if len(sample) > _NUMBER_CHECK_MAX_CHARS:
        return None
    lines = [line for line in sample.split("\n") if line.strip()]
    if len(lines) < 2:
        return None
    for delimiter in _SNIFFED_DELIMITERS.replace(",", ""):
        counts = {line.count(delimiter) for line in lines}
        if len(counts) != 1 or 0 in counts:
            continue
        columns = list(zip(*(line.split(delimiter) for line in lines)))
        # -- a delimiter that ends every line has nothing beside the numbers --
        if sum(any(cell.strip() for cell in column) for column in columns) < 2:
            continue
        if any(_holds_several_fields(cell) for _, *cells in columns for cell in cells):
            continue
        for _, *cells in columns:
            if any("," in cell for cell in cells) and all(map(_NUMBER_CELL.fullmatch, cells)):
                return delimiter
    return None


def _sniff_delimiter(first_line: str) -> str:
    """Sniff common field separators on the first line, treating other text as one column."""
    try:
        return csv.Sniffer().sniff(_delimiter_sample(first_line), _SNIFFED_DELIMITERS).delimiter
    except csv.Error:
        return _ONE_COLUMN_DELIMITER


def _first_record_width(
    chunks: Iterator[str],
    delimiter: str,
    python_engine: bool,
    max_cells: int,
    raise_limit_exceeded: Callable[[int, int], NoReturn],
    skip_initial_space: bool = False,
) -> tuple[int, Iterator[str]]:
    """The field count of the first non-blank record, and the chunks that follow it.

    Follows the quoting rules Pandas applies by default: a `"` opens a quoted field only at the
    start of a field, `""` inside a quoted field is a literal quote, and delimiters and newlines
    inside a quoted field are part of the field. A record with no delimiter is blank when Pandas
    skips it: for its C engine when it has no quote and only spaces and tabs; for its Python engine
    when its one field's value, quoted or not, is empty or only `str.isspace()` characters. The
    count is 0 when there is no non-blank record. The limit is applied to the record alone. With
    `skip_initial_space`, spaces at the start of a field are skipped.
    """
    is_blank = str.isspace if python_engine else (lambda text: not text.strip(" \t"))
    special = re.compile(f"[{re.escape(delimiter)}\n]")
    in_quotes = quote_pending = has_content = False
    at_field_start = True
    n_delimiters = 0

    for chunk in chunks:
        i, n = 0, len(chunk)
        while i < n:
            if in_quotes:
                if quote_pending:
                    quote_pending = False
                    if chunk[i] == '"':  # -- `""` is a literal quote --
                        has_content = True
                        i += 1
                    else:  # -- the quote closed the quoted part; the field continues --
                        in_quotes = False
                    continue
                j = chunk.find('"', i)
                # -- the Python engine judges blankness by the value, quoted text included --
                quoted_text = chunk[i:] if j < 0 else chunk[i:j]
                if quoted_text and not quoted_text.isspace():
                    has_content = True
                if j < 0:
                    break
                quote_pending, i = True, j + 1
                continue

            if skip_initial_space and at_field_start and chunk[i] == " ":
                i += 1
                continue

            if at_field_start and chunk[i] == '"':
                # -- a quote alone makes a record non-blank for the C engine, which skips blank
                # -- lines before parsing quotes --
                in_quotes, at_field_start = True, False
                has_content = has_content or not python_engine
                i += 1
                continue

            match = special.search(chunk, i)
            j = match.start() if match else n
            if j > i:
                at_field_start = False
                has_content = has_content or not is_blank(chunk[i:j])
            if match is None:
                break
            i = j + 1
            if chunk[j] == delimiter:
                n_delimiters += 1
                has_content = at_field_start = True
                if n_delimiters + 1 > max_cells:
                    raise_limit_exceeded(1, n_delimiters + 1)
            elif has_content:  # -- end of the first record --
                if n_delimiters + 1 > max_cells:
                    raise_limit_exceeded(1, n_delimiters + 1)
                return n_delimiters + 1, itertools.chain([chunk[i:]], chunks)
            else:  # -- a blank line, which Pandas skips --
                at_field_start = True

    if not has_content:
        return 0, iter(())
    if n_delimiters + 1 > max_cells:
        raise_limit_exceeded(1, n_delimiters + 1)
    return n_delimiters + 1, iter(())


def _read_whole_lines(file: IO[bytes], limit: int) -> list[bytes]:
    """The first whole lines of `file`, each keeping its terminator, as `readlines(limit)`.

    A reader with no line reads of its own is sampled by chunk reads instead: a zstd stream
    raises `io.UnsupportedOperation` from `readlines()` without consuming any bytes, so each
    chunk is scanned once for line breaks, fragments of an incomplete line are retained until
    the line is completed or the stream ends, and the sample stops after the first whole line
    that passes `limit`, the same whole lines `readlines()` leaves a limit-truncated line out
    of.
    """
    try:
        return file.readlines(limit)
    except io.UnsupportedOperation:
        pass
    lines: list[bytes] = []
    pending: list[bytes] = []  # -- fragments of a line that continues in the next chunk --
    total = 0
    while True:
        chunk = file.read(_CSV_CHUNK_CHARS)
        if not chunk:
            # -- end of file: a last line with no terminator is whole, not truncated --
            if pending:
                lines.append(b"".join(pending))
            return lines
        start = 0
        while True:
            end = chunk.find(b"\n", start)
            if end < 0:
                # -- an unterminated line, perhaps continued in the next chunk --
                tail = chunk[start:]
                if tail:
                    pending.append(tail)
                break
            line = b"".join(pending) + chunk[start : end + 1]
            pending.clear()
            lines.append(line)
            total += len(line)
            if total > limit:
                return lines
            start = end + 1


class _RecordWidths:
    """The field count of the widest record in text fed to it chunk by chunk.

    Starts at the beginning of a record and follows the quoting rules of `_first_record_width()`:
    a `"` opens a quoted field only at the start of a field, `""` inside a quoted field is a
    literal quote, and delimiters and newlines inside a quoted field are part of the field. Blank
    lines need no rule of their own: a blank line is one field, which is never wider than the
    first, non-blank, record.

    Text outside quotes is measured a line at a time with `str.count()`, so the scan takes a step
    for each line and each quote rather than for each field.
    """

    def __init__(self, delimiter: str, skip_initial_space: bool = False):
        self._delimiter = delimiter
        self._skip_initial_space = skip_initial_space
        self._completed_rows = 0
        self.row_count = 0
        self._widest = 0
        self._n_delimiters = 0  # -- in the record being read --
        self._at_field_start = True
        self._in_quotes = False
        self._quote_pending = False  # -- a `"` in a quoted field, which may begin a `""` --

    def feed(self, chunk: str) -> int:
        """Scan `chunk`; the widest record so far, the one not yet ended included."""
        delimiter, widest, n_delimiters = self._delimiter, self._widest, self._n_delimiters
        at_field_start, in_quotes = self._at_field_start, self._in_quotes
        i, n = 0, len(chunk)
        last_record_end = -1
        if self._quote_pending and n:
            # -- the previous chunk ended with a quote inside a quoted field --
            self._quote_pending = False
            if chunk[0] == '"':  # -- `""` is a literal quote --
                i = 1
            else:  # -- the quote closed the quoted part; the field continues --
                in_quotes = False

        while i < n:
            if in_quotes:
                j = chunk.find('"', i)
                if j < 0:
                    break
                if j + 1 == n:  # -- whether it begins a `""` is up to the next chunk --
                    self._quote_pending = True
                    break
                if chunk[j + 1] == '"':  # -- `""` is a literal quote --
                    i = j + 2
                else:  # -- the quote closed the quoted part; the field continues --
                    in_quotes, i = False, j + 1
                continue

            # -- unquoted text runs to the next quote; each "\n" in it ends a record --
            quote = chunk.find('"', i)
            end = n if quote < 0 else quote
            while (newline := chunk.find("\n", i, end)) >= 0:
                widest = max(widest, n_delimiters + chunk.count(delimiter, i, newline) + 1)
                n_delimiters, at_field_start = 0, True
                i = newline + 1
                last_record_end = i
                self._completed_rows += 1
            if i < end:
                n_delimiters += chunk.count(delimiter, i, end)
                text = chunk[i:end].rstrip(" ") if self._skip_initial_space else chunk[i:end]
                if text:
                    at_field_start = text[-1] == delimiter
                i = end
            if quote >= 0:  # -- a quote anywhere but at the start of a field is literal text --
                in_quotes, at_field_start = at_field_start, False
                i = quote + 1

        self.row_count = self._completed_rows + (last_record_end != n)
        self._widest, self._n_delimiters = widest, n_delimiters
        self._at_field_start, self._in_quotes = at_field_start, in_quotes
        return max(widest, n_delimiters + 1)


# -- the most a copy of a stream that cannot seek holds in memory before it spills to a temporary
# -- file, the same bound `partition_tsv()` gives the copy it makes of such a stream --
_SPOOL_MAX_MEMORY_BYTES = 64 * 1024 * 1024
# -- how much of `file` one read of the copy asks for --
_SPOOL_COPY_CHUNK_BYTES = 1024 * 1024


@contextlib.contextmanager
def _spooled_copy(file: IO[bytes]) -> Iterator[IO[bytes]]:
    """The rest of `file`, from where it stands, copied once to a temporary file.

    `file` is read to its end, one chunk at a time. A non-blocking raw stream whose read would
    block returns `None` rather than bytes, which `shutil.copyfileobj()` takes for end-of-file, so
    the partitioners would be handed a prefix of the stream as if it were the whole file. Such a
    read raises `ValueError` instead, and the copy is closed with nothing partitioned; a read that
    raises `BlockingIOError` propagates it, closing the copy the same way. A non-blocking stream
    whose data is all readable and whose writer has closed is read like any other.
    """
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_MEMORY_BYTES) as copy:
        while True:
            # -- a non-blocking raw stream gives `None` where a blocking one would wait --
            chunk = cast("bytes | None", file.read(_SPOOL_COPY_CHUNK_BYTES))
            if chunk is None:
                raise ValueError(
                    "file cannot be read to its end: a read would block (the stream is non-blocking"
                    " and has nothing to give right now)"
                )
            if not chunk:
                break
            copy.write(chunk)
        yield cast(IO[bytes], copy)


class _CsvPartitioningContext:
    """Encapsulates the partitioning-run details.

    Provides access to argument values and especially encapsulates computation of values derived
    from those values so they don't obscure the core partitioning logic.
    """

    def __init__(
        self,
        file_path: str | None = None,
        file: IO[bytes] | None = None,
        include_header: bool = False,
    ):
        self._file_path = file_path
        self._file = file
        self._include_header = include_header
        self._copy_of_file: IO[bytes] | None = None
        self._copy_scope = contextlib.ExitStack()  # -- closes the copy, see `.close()` --

    @classmethod
    def load(
        cls,
        file_path: str | None,
        file: IO[bytes] | None,
        include_header: bool,
    ) -> _CsvPartitioningContext:
        return cls(file_path=file_path, file=file, include_header=include_header)._validate()

    def sniff_delimiter(self, encoding: str | None) -> str | None:
        """The CSV delimiter, nominally a comma ",".

        `None` for a single-column CSV file which naturally has no delimiter.
        """
        sniffer = csv.Sniffer()
        num_bytes = 65536

        with self.open() as file:
            # -- read whole lines, sniffer can be confused by a trailing partial line --
            # -- decode the lines as one text: a multi-byte encoding such as UTF-16 splits
            # -- a "\n" code unit between two binary lines --
            decoder = codecs.getincrementaldecoder(encoding or "utf-8")()
            text = decoder.decode(b"".join(_read_whole_lines(file, num_bytes)))
            if sep_line := _SEP_LINE.match(_strip_leading_bom(text)[0]):
                return sep_line["delimiter"]
            lines = text.split("\n")
            data = "\n".join([ln + "\n" for ln in lines[:-1]] + ([lines[-1]] if lines[-1] else []))

        try:
            sample = _delimiter_sample(_normalize_line_endings(data))
            if delimiter := _delimiter_beside_numbers(sample):
                return delimiter
            return sniffer.sniff(sample, delimiters=_CSV_DELIMITERS).delimiter
        except csv.Error:
            # -- sniffing will fail on single-column csv as no default can be assumed --
            return None

    @cached_property
    def header(self) -> int | None:
        """Identifies the header row, if any, to Pandas, by idx."""
        return 0 if self._include_header else None

    @cached_property
    def last_modified(self) -> str | None:
        """The best last-modified date available, None if no sources are available."""
        return (
            None
            if not self._file_path or is_temp_file_path(self._file_path)
            else get_last_modified_date(self._file_path)
        )

    @contextlib.contextmanager
    def open(self) -> Iterator[IO[bytes]]:
        """Encapsulates complexity of dealing with file-path or file-like-object.

        Provides an `IO[bytes]` object as the "common-denominator" document source.

        Must be used as a context manager using a `with` statement:

            with self._file as file:
                do things with file

        File is guaranteed to be at read position 0 when called.
        """
        if self._file_path:
            # -- the sniff, the size check, and the read each open the local file afresh --
            with open_file_path(self._file_path) as file:
                yield file
        else:
            file = self._rereadable_file()
            # -- Be polite on principle. Reset file-pointer both before and after use --
            file.seek(0)
            try:
                yield file
            finally:
                file.seek(0)

    def _rereadable_file(self) -> IO[bytes]:
        """`self._file`, or the copy of it made for a stream that cannot seek back.

        The delimiter sniff, the size check and the read each read `self._file` from its start.
        A stream that cannot seek back, such as the read end of a pipe, can be read only once, so
        the rest of it is copied once to a temporary file, which spills to disk when large, and
        every read then takes the copy; `close()` removes it. A read that returns `None` because
        it would block raises `ValueError` rather than end the copy early, and one that raises
        `BlockingIOError` propagates it. A reader without the optional `seekable()` query is
        rewound as it always has been.
        """
        if self._copy_of_file is not None:
            return self._copy_of_file
        file = cast(IO[bytes], self._file)  # -- guaranteed by `._validate()` --
        seekable = getattr(file, "seekable", None)
        if not callable(seekable) or seekable():
            return file
        self._copy_of_file = self._copy_scope.enter_context(_spooled_copy(file))
        return self._copy_of_file

    def close(self) -> None:
        """Close the copy made of a `file` that cannot seek, when there is one."""
        self._copy_scope.close()
        self._copy_of_file = None

    def _validate(self) -> _CsvPartitioningContext:
        """Raise on invalid argument values."""
        if self._file_path is None and self._file is None:
            raise ValueError("either file-path or file-like object must be provided")
        return self
