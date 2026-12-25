"""Provides `partition_ndjson()`.

Partitions any valid NDJSON document. Serialized Unstructured output (one element-dict per line)
is "rehydrated" back into its constituent elements, essentially the same function as
`elements_from_json()`; this allows a document of already-partitioned elements to be combined
transparently with other documents in a partitioning run and allows multiple (low-cost) chunking
runs to be performed on a document while only incurring partitioning cost once. Any other valid
NDJSON (arbitrary customer records) is converted to `Text` elements containing the pretty-printed
JSON, one per line.
"""

from __future__ import annotations

import json
from typing import IO, Any, Optional

from unstructured.chunking import add_chunking_strategy
from unstructured.documents.elements import Element, Text, process_metadata
from unstructured.file_utils.filetype import FileType, add_metadata_with_filetype
from unstructured.file_utils.ndjson import parse_line, split_lines
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.json_partitioning import (
    is_element_shaped_dict,
    loads_strict_json,
    pretty_json_text,
    read_json_text,
    rehydrate_elements,
)
from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.telemetry import partition_runtime_telemetry


@partition_runtime_telemetry("ndjson")
@process_metadata()
@add_metadata_with_filetype(FileType.NDJSON)
@add_chunking_strategy
def partition_ndjson(
    filename: Optional[str] = None,
    file: Optional[IO[bytes]] = None,
    text: Optional[str] = None,
    metadata_last_modified: Optional[str] = None,
    encoding: Optional[str] = None,
    **kwargs: Any,
) -> list[Element]:
    """Partitions an NDJSON document into its constituent elements.

    Operates in two modes:

    - Rehydration: lines of serialized Unstructured elements are converted back into those
      elements.
    - Arbitrary NDJSON: any other valid NDJSON becomes one `Text` element per line, containing
      the pretty-printed JSON of that line's value.

    Blank lines are skipped; a file that is empty or all-blank yields no elements. The mode is
    chosen by a shape predicate: when every line's value looks like a serialized element
    (recognized `type` with its required field of the right type, and a dict `metadata` when
    present) the lines rehydrate; anything else partitions as arbitrary NDJSON, including a file
    mixing element-shaped and arbitrary lines (no partial rehydration). Element-shaped lines
    whose contents cannot be rehydrated (e.g. corrupt `metadata`) raise `ValueError`.
    Limitation: customer lines that all happen to look like serialized elements (e.g.
    `{"type": "Title", "text": ...}`) rehydrate instead of being treated as arbitrary NDJSON.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object as bytes --> open(filename, "rb").
    text
        The string representation of the .json document.
    encoding
        The encoding method used to decode the input bytes when drawn from `filename` or `file`.
        Defaults to detecting the encoding when not specified.
    metadata_last_modified
        Override the modification date for every element. By default, serialized elements
        retain their individual source timestamps (including missing values). Arbitrary
        records use the NDJSON file's modification time when a filename is supplied.
    """
    if text is not None and text.strip() == "" and not file and not filename:
        return []

    exactly_one(filename=filename, file=file, text=text)

    file_text = ""
    if filename is not None:
        file_text = read_json_text(filename=filename, encoding=encoding)

    elif file is not None:
        file_text = read_json_text(file=file, encoding=encoding)
        if not hasattr(file, "seekable") or file.seekable():
            file.seek(0)

    elif text is not None:
        file_text = str(text)

    values: list[Any] = []
    try:
        for line in split_lines(file_text):
            if not line.strip():
                continue
            values.extend(parse_line(line, loads_strict_json))
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("Not a valid ndjson")

    if not values:
        return []

    if all(is_element_shaped_dict(value) for value in values):
        # -- Branch A: rehydrate serialized Unstructured elements --
        elements = rehydrate_elements(values)
        if not metadata_last_modified:
            return elements
    else:
        # -- Branch B: arbitrary NDJSON, strictly one Text element per line value --
        elements = [Text(text=pretty_json_text(value)) for value in values]

    last_modified = metadata_last_modified or (
        get_last_modified_date(filename) if filename else None
    )
    for element in elements:
        element.metadata.last_modified = last_modified

    return elements
