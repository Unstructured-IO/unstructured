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
        and `file` must be provided. A stream that cannot seek back, such as the read end of a
        pipe, is read once into a temporary file.
    encoding
        The encoding method used to decode the text input. If None, utf-8 will be used.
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

    ctx = _CsvPartitioningContext.load(
        file_path=filename,
        file=file,
        encoding=encoding,
        include_header=include_header,
        infer_table_structure=infer_table_structure,
    )

    csv.field_size_limit(CSV_FIELD_LIMIT)
    try:
        with ctx.open() as file:
            check_cell_count(file, ctx.delimiter, ctx.encoding, header=ctx.header is not None)
        with ctx.open() as file:
            dataframe = read_delimited_text(
                file, sep=ctx.delimiter, header=ctx.header, encoding=ctx.encoding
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


def read_delimited_text(
    file: IO[bytes], *, sep: str | None, header: int | None, encoding: str | None
) -> pd.DataFrame:
    """Read delimited text from `file` into a data-frame, with each lone "\r" made a "\n".

    Pandas 2.x's C tokenizer mishandles a lone "\r" line ending followed by a whitespace-only line
    while skipping blank lines: it emits 2^18 empty rows for each, so a few bytes become millions
    of rows inside `pd.read_csv()`, before any limit can be checked. Pandas therefore reads the
    file through `_LoneCarriageReturnReader`, which streams it with each "\r" not followed by "\n"
    converted to "\n". "\r\n" is left alone, so text inside quoted fields of a "\r\n" file is
    unchanged.

    When `sep` is `None` the delimiter is sniffed by `_sniff_delimiter()` from the first non-blank
    line, the same way `check_cell_count()` measures it, rather than leaving Pandas to sniff its
    own.
    """
    reader = _LoneCarriageReturnReader(file, encoding)
    # -- each cell is read as the text the file holds: by default Pandas empties a cell that says
    # -- "N/A", "NULL" or "None", turns a column of whole numbers with one empty cell into floats
    # -- (12 reads "12.0") and drops the leading zeros of a code such as "007" --
    cells_as_written = {"dtype": str, "keep_default_na": False}
    # -- the first non-blank line is peeked once for the sniff, the way it always has been: the
    # -- sample the sniff joins is a whole record of any size, so it is passed as a temporary
    # -- rather than held through the read. A repeated header label is restored from the first
    # -- line the read itself would not skip --
    first_line = ""
    try:
        if sep is None:
            sep = _sniff_delimiter(_normalize_line_endings(reader.peek_first_non_blank_line()))
            if header == 0:
                # -- a line the sniff skipped can hold the header record: re-peek with the
                # -- sniffed delimiter, now that it is known --
                first_line = _peek_header_line(reader, sep)
            # -- the C engine does not sniff, so keep the Python engine this path has always used --
            dataframe = pd.read_csv(
                reader, sep=sep, header=header, engine="python", **cells_as_written
            )
        else:
            if header == 0:
                first_line = _peek_header_line(reader, sep)
            dataframe = pd.read_csv(reader, sep=sep, header=header, **cells_as_written)
    except pd.errors.EmptyDataError:
        # -- an empty file, or one of only blank lines, has no columns; the partitioners turn that
        # -- into no elements, the same as partitioning an empty text, markdown or HTML file --
        return pd.DataFrame()
    return _restore_repeated_header_labels(dataframe, first_line=first_line, sep=sep, header=header)


def _restore_repeated_header_labels(
    dataframe: pd.DataFrame, *, first_line: str, sep: str, header: int | None
) -> pd.DataFrame:
    """Give `dataframe` the header labels the file holds where Pandas has renamed a repeated one.

    Pandas makes a repeated label unique as it reads the header record, writing "name.1" for a
    second "name". When a genuine "name.1" label is also present, Pandas names the repeated
    "name" column "name.2". Each label the file holds is restored to its column; an empty
    header cell keeps the "Unnamed: n" label Pandas gives it, which is what `partition_csv()`
    and `partition_tsv()` have always emitted.

    The header record is parsed from `first_line`, the first line the read itself would not
    skip, peeked by `_peek_header_line()`. The labels are left as Pandas wrote them when that
    line does not hold a whole record, or when the peek gave up and returned "". The record is
    split by `_split_header_record()`, which does not consult the csv module's process-wide
    field-size limit, so the labels do not depend on what an earlier partition set it to.
    """
    if header != 0 or len(sep) != 1 or not first_line:
        return dataframe
    if not _record_is_complete(first_line, sep):
        return dataframe
    fields = _split_header_record(first_line, sep)
    labels = [field for field in fields if field != ""]
    if len(labels) == len(set(labels)) or len(fields) != len(dataframe.columns):
        return dataframe
    dataframe.columns = [
        field if field != "" else label for field, label in zip(fields, dataframe.columns)
    ]
    return dataframe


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


def _record_is_complete(line: str, sep: str) -> bool:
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
        if at_field_start and char == '"':
            in_quotes, at_field_start = True, False
        elif char == sep:
            at_field_start = True
        else:
            at_field_start = False
    return not in_quotes or quote_pending


def _split_header_record(line: str, sep: str) -> list[str]:
    """The fields of `line`, split the way the csv module would split them, without its limit.

    The record is whole within the line, as `_record_is_complete()` has checked, so no field
    spans lines and the only line ending is the one the line ends with, which is not field text.
    A field is opened by a quote only at its start, a pair of quotes inside a quoted field is one
    literal quote, and a character after the quote closing a field is literal text of it.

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


def check_cell_count(
    file: IO[bytes], delimiter: str | None, encoding: str | None, *, header: bool = False
) -> None:
    """Raise `UnprocessableEntityError` when `file` would span more than `CSV_MAX_CELLS` cells.

    Pandas sizes the data-frame by the first record and pads every shorter record out to that
    width, so a tiny file whose first line is a long run of delimiters can span millions of cells.
    The span is measured here before Pandas allocates anything, reading `file` in fixed-size chunks
    from its current position, with each line ending counted as one "\n", and the scan stops as
    soon as the limit is passed:

    - columns are the fields of the first record, counted with Pandas' quoting rules without
      building the fields;
    - rows are counted as line terminators after it. That is an upper bound, since blank lines and
      newlines inside quoted fields count too, so the scan can over-count but never under-count.

    With `header`, the first record is the header, and Pandas makes the fields a data row has
    beyond it an implicit index: its C engine takes their number from the first data row, and its
    Python engine also from the second, which can make the first data row the index names. So the
    columns are the widest of the header and the first two data records, each measured the same
    way; any later, wider row is an error in Pandas.

    This is a conservative estimate of the cells Pandas will build, not a bound on memory or bytes
    read: blank lines held while sniffing, or a stream spooled because it cannot seek, still take
    space in proportion to the input.
    """
    max_cells = env_config.CSV_MAX_CELLS
    chunks = (_normalize_line_endings(c) for c in _iter_decoded_chunks(file, encoding))

    def raise_limit_exceeded(n_rows: int, n_cols: int) -> NoReturn:
        raise UnprocessableEntityError(
            f"File exceeds the maximum of {max_cells:,} table cells (CSV_MAX_CELLS): it spans"
            f" at least {n_rows:,} rows x {n_cols:,} columns."
        )

    # -- with no delimiter given, `read_delimited_text()` sniffs one and uses Pandas' Python
    # -- engine, which skips more kinds of blank line --
    python_engine = delimiter is None
    if delimiter is None:
        first_line, chunks = _peek_first_non_blank_line(chunks)
        delimiter = _sniff_delimiter(first_line)

    n_cols, chunks = _first_record_width(
        chunks, delimiter, python_engine, max_cells, raise_limit_exceeded
    )
    if n_cols == 0:
        return
    n_rows = 1

    if header:
        # -- the first two data records decide how many implicit-index columns Pandas adds --
        for _ in range(2):
            width, chunks = _first_record_width(
                chunks, delimiter, python_engine, max_cells, raise_limit_exceeded
            )
            if width == 0:
                return
            n_rows, n_cols = n_rows + 1, max(n_cols, width)
            if n_rows * n_cols > max_cells:
                raise_limit_exceeded(n_rows, n_cols)

    # -- each later "\n" ends a row, and so does end-of-file when the last line is unterminated --
    unterminated = False
    for chunk in chunks:
        if n_terminators := chunk.count("\n"):
            n_rows += n_terminators
            unterminated = not chunk.endswith("\n")
        elif chunk:
            unterminated = True
        if (n_rows + unterminated) * n_cols > max_cells:
            raise_limit_exceeded(n_rows + unterminated, n_cols)


# -- the delimiter of a file with no usable one, which is then read as one column. It is the ASCII
# -- "unit separator", so a file that does contain it is split on it, the same way by both
# -- `check_cell_count()` and Pandas --
_ONE_COLUMN_DELIMITER = "\x1f"

_CSV_CHUNK_CHARS = 1 << 16


class _LoneCarriageReturnReader(io.TextIOBase):
    """Text stream of `file`, decoded in chunks, with each "\r" not followed by "\n" made a "\n".

    A "\r" ending a chunk is held back until the next chunk shows whether it starts a "\r\n". The
    file is read in chunks: decoded chunks wait in a queue until they are read, and the lines
    `.peek_first_non_blank_line()` looks past stay queued after it returns. A peek given a chunk
    budget gives up past it rather than queue more, so a bounded peek holds no more of the file
    than that budget, however long the blank lines ahead of the line it looks for.

    Each character is copied a bounded number of times however the text is read, so reading is
    linear in the size of the file; `._chars_copied` counts the copies.
    """

    def __init__(self, file: IO[bytes], encoding: str | None):
        self._file = file
        self._decoder = codecs.getincrementaldecoder(_python_encoding(encoding))()
        self._chunks: collections.deque[str] = collections.deque()
        self._offset = 0  # -- read position in the first queued chunk --
        self._held_cr = False
        self._at_start = True
        self._eof = False
        self._chars_copied = 0

    def peek_first_non_blank_line(
        self,
        *,
        line_is_blank: Callable[[str], bool] | None = None,
        max_peek_chunks: int | None = None,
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
                    return self._join(line_parts)
                if line_parts[-1].endswith("\n"):
                    line_parts = []
                if end == len(chunk):
                    idx, start = idx + 1, 0
                else:
                    start = end
        except _TooFarToPeek:
            return ""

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


def _sniff_delimiter(first_line: str) -> str:
    """The delimiter `csv.Sniffer` finds in `first_line`, or `_ONE_COLUMN_DELIMITER`."""
    try:
        delimiter = csv.Sniffer().sniff(first_line).delimiter
    except csv.Error:
        return _ONE_COLUMN_DELIMITER
    # -- a quote or line ending cannot delimit fields --
    return _ONE_COLUMN_DELIMITER if delimiter in ('"', "\n", "\r") else delimiter


def _iter_decoded_chunks(file: IO[bytes], encoding: str | None) -> Iterator[str]:
    """Generate the text of `file` in chunks of up to `_CSV_CHUNK_CHARS` bytes, decoded."""
    # -- `errors="replace"` so the scan never fails on a file Pandas would read --
    decoder = codecs.getincrementaldecoder(_python_encoding(encoding))(errors="replace")
    at_start = True
    while chunk := file.read(_CSV_CHUNK_CHARS):
        text = decoder.decode(chunk)
        if at_start:
            text, at_start = _strip_leading_bom(text)
        if text:
            yield text
    if text := decoder.decode(b"", final=True):
        yield text.lstrip("\ufeff") if at_start else text


def _peek_first_non_blank_line(chunks: Iterator[str]) -> tuple[str, Iterator[str]]:
    """The first line of `chunks` that is not blank, and all of `chunks`, that line included.

    The line ends with its "\n"; it is "" when every line is blank. Each chunk read is queued
    unchanged for the returned chunks, and only the non-blank line itself is copied.
    """
    read: list[str] = []
    line_parts: list[str] = []  # -- the current line, kept only until it proves blank --
    for chunk in chunks:
        read.append(chunk)
        start = 0
        while start < len(chunk):
            end = chunk.find("\n", start) + 1 or len(chunk)
            segment = chunk[start:end]
            line_parts.append(segment)
            if segment and not segment.isspace():
                if not segment.endswith("\n"):
                    # -- complete the line from the chunks that follow --
                    for more in chunks:
                        read.append(more)
                        end = more.find("\n") + 1 or len(more)
                        line_parts.append(more[:end])
                        if line_parts[-1].endswith("\n"):
                            break
                return "".join(line_parts), itertools.chain(read, chunks)
            if segment.endswith("\n"):
                line_parts = []
            start = end
    line = "".join(line_parts)
    return (line if line.strip() else ""), iter(read)


def _first_record_width(
    chunks: Iterator[str],
    delimiter: str,
    python_engine: bool,
    max_cells: int,
    raise_limit_exceeded: Callable[[int, int], NoReturn],
) -> tuple[int, Iterator[str]]:
    """The field count of the first non-blank record, and the chunks that follow it.

    Follows the quoting rules Pandas applies by default: a `"` opens a quoted field only at the
    start of a field, `""` inside a quoted field is a literal quote, and delimiters and newlines
    inside a quoted field are part of the field. A record with no delimiter is blank when Pandas
    skips it: for its C engine when it has no quote and only spaces and tabs; for its Python engine
    when its one field's value, quoted or not, is empty or only `str.isspace()` characters. The
    count is 0 when there is no non-blank record. The limit is applied to the record alone.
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


# -- the most a copy of a stream that cannot seek holds in memory before it spills to a temporary
# -- file, the same bound `partition_tsv()` gives the copy it makes of such a stream --
_SPOOL_MAX_MEMORY_BYTES = 64 * 1024 * 1024


@contextlib.contextmanager
def _spooled_copy(file: IO[bytes]) -> Iterator[IO[bytes]]:
    """The rest of `file`, from where it stands, copied once to a temporary file."""
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_MEMORY_BYTES) as copy:
        shutil.copyfileobj(file, copy)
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
        encoding: str | None = None,
        include_header: bool = False,
        infer_table_structure: bool = True,
    ):
        self._file_path = file_path
        self._file = file
        self._encoding = encoding
        self._include_header = include_header
        self._infer_table_structure = infer_table_structure
        self._copy_of_file: IO[bytes] | None = None
        self._copy_scope = contextlib.ExitStack()  # -- closes the copy, see `.close()` --

    @classmethod
    def load(
        cls,
        file_path: str | None,
        file: IO[bytes] | None,
        encoding: str | None,
        include_header: bool,
        infer_table_structure: bool,
    ) -> _CsvPartitioningContext:
        return cls(
            file_path=file_path,
            file=file,
            encoding=encoding,
            include_header=include_header,
            infer_table_structure=infer_table_structure,
        )._validate()

    @cached_property
    def delimiter(self) -> str | None:
        """The CSV delimiter, nominally a comma ",".

        `None` for a single-column CSV file which naturally has no delimiter.
        """
        sniffer = csv.Sniffer()
        num_bytes = 65536

        with self.open() as file:
            # -- read whole lines, sniffer can be confused by a trailing partial line --
            data = "\n".join(
                ln.decode(self._encoding or "utf-8") for ln in _read_whole_lines(file, num_bytes)
            )

        try:
            return sniffer.sniff(data, delimiters=",;|").delimiter
        except csv.Error:
            # -- sniffing will fail on single-column csv as no default can be assumed --
            return None

    @cached_property
    def header(self) -> int | None:
        """Identifies the header row, if any, to Pandas, by idx."""
        return 0 if self._include_header else None

    @cached_property
    def encoding(self) -> str | None:
        """The encoding to use for reading the file."""
        return self._encoding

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
            yield file
            file.seek(0)

    def _rereadable_file(self) -> IO[bytes]:
        """`self._file`, or the copy of it made for a stream that cannot seek back.

        The delimiter sniff, the size check and the read each read `self._file` from its start.
        A stream that cannot seek back, such as the read end of a pipe, can be read only once, so
        the rest of it is copied once to a temporary file, which spills to disk when large, and
        every read then takes the copy; `close()` removes it. A reader without the optional
        `seekable()` query is rewound as it always has been.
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
