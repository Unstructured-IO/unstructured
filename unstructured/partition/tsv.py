from __future__ import annotations

import contextlib
import shutil
import tempfile
from typing import IO, Any, Iterator, Optional, cast

from unstructured.chunking import add_chunking_strategy
from unstructured.common.html_table import HtmlTable
from unstructured.documents.elements import Element, ElementMetadata, Table
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import (
    exactly_one,
    rewind_if_spooled,
)
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.csv import (
    check_cell_count,
    dataframe_to_html,
    dataframe_to_text,
    detect_delimited_text_encoding,
    open_file_path,
    read_delimited_text,
)
from unstructured.telemetry import partition_runtime_telemetry

DETECTION_ORIGIN: str = "tsv"


@partition_runtime_telemetry("tsv")
@apply_metadata(FileType.TSV)
@add_chunking_strategy
def partition_tsv(
    filename: Optional[str] = None,
    *,
    file: Optional[IO[bytes]] = None,
    encoding: Optional[str] = None,
    include_header: bool = False,
    infer_table_structure: bool = True,
    **kwargs: Any,
) -> list[Element]:
    """Partitions TSV files into document elements.

    Parameters
    ----------
    filename
        The OS opens this path through its filesystem API. Pandas receives only the open file
        handle. For example, "https://host/x.tsv" is treated as a filesystem path. Compression
        is inferred from the filename, such as "x.tsv.gz". To fetch an HTTP(S) document, pass
        its address as `url` to `partition()`.
    file
        A file-like object using "rb" mode --> open(filename, "rb"). Exactly one of `filename`
        and `file` must be provided.
    encoding
        The encoding method used to decode the text input. If None, utf-8 is used for a file that
        is valid UTF-8, and the encoding is detected for any other file.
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

    header = 0 if include_header else None

    if filename:
        # -- the encoding detection, the size check and the read each open the local file afresh --
        if encoding is None:
            with open_file_path(filename) as f:
                encoding = detect_delimited_text_encoding(f)
        with open_file_path(filename) as f:
            n_columns = check_cell_count(f, "\t", encoding, header=include_header)
        with open_file_path(filename) as f:
            dataframe = read_delimited_text(
                f, sep="\t", header=header, encoding=encoding, n_columns=n_columns
            )
    else:
        assert file is not None
        # -- Note(scanny): `SpooledTemporaryFile` on Python<3.11 does not implement `.readable()`
        # -- which triggers an exception on `pd.DataFrame.read_csv()` call.
        f = rewind_if_spooled(file)
        with _rereadable(f) as f:
            start = f.tell()
            if encoding is None:
                encoding = detect_delimited_text_encoding(f)
                f.seek(start)
            n_columns = check_cell_count(f, "\t", encoding, header=include_header)
            f.seek(start)
            dataframe = read_delimited_text(
                f, sep="\t", header=header, encoding=encoding, n_columns=n_columns
            )

    if not len(dataframe.columns):
        # -- an empty file holds no table --
        return []

    if infer_table_structure:
        html_table = HtmlTable.from_html_text(dataframe_to_html(dataframe, header=include_header))
        text, text_as_html = html_table.text, html_table.html
    else:
        text, text_as_html = dataframe_to_text(dataframe, header=include_header), None

    metadata = ElementMetadata(
        filename=filename,
        last_modified=get_last_modified_date(filename) if filename else None,
        text_as_html=text_as_html,
    )
    metadata.detection_origin = DETECTION_ORIGIN

    return [Table(text=text, metadata=metadata)]


@contextlib.contextmanager
def _rereadable(file: IO[bytes]) -> Iterator[IO[bytes]]:
    """`file` itself if it can seek, otherwise a spooled copy of the rest of it.

    The size check and the read each read the file, so a stream that cannot seek back (e.g. a
    pipe or socket) is copied once to a temporary file, which spills to disk when large.
    """
    try:
        seekable = file.seekable()
    except (AttributeError, ValueError):
        seekable = False
    if seekable:
        yield file
        return
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_MEMORY_BYTES) as copy:
        shutil.copyfileobj(file, copy)
        copy.seek(0)
        yield cast(IO[bytes], copy)


_SPOOL_MAX_MEMORY_BYTES = 64 * 1024 * 1024
