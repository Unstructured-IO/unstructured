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

from unstructured.chunking.dispatch import chunk
from unstructured.documents.elements import Element, Text, assign_and_map_hash_ids
from unstructured.file_utils.model import FileType
from unstructured.file_utils.ndjson import parse_line, split_lines
from unstructured.partition.common.common import add_element_metadata, exactly_one
from unstructured.partition.common.json_partitioning import (
    is_element_shaped_dict,
    loads_strict_json,
    pretty_json_text,
    read_json_text,
    rehydrate_elements,
)
from unstructured.partition.common.metadata import get_last_modified_date, set_element_hierarchy
from unstructured.telemetry import partition_runtime_telemetry


@partition_runtime_telemetry("ndjson")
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
      elements. Supplied ids and `parent_id`s are kept; a record without an `element_id` (or with
      an empty one) gets a stable id and, unless it carries one, an inferred `parent_id`.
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
    # -- blank text yields no elements but, like any other input, still goes through chunking --
    blank_text = text is not None and text.strip() == "" and not file and not filename
    if not blank_text:
        exactly_one(filename=filename, file=file, text=text)

    file_text = ""
    if blank_text:
        file_text = text or ""
    elif filename is not None:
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

    # -- an empty or all-blank file has no values; it takes the arbitrary-NDJSON path with no
    # -- elements, so the requested chunking strategy is still dispatched (and validated) --
    is_rehydration = bool(values) and all(is_element_shaped_dict(value) for value in values)
    if is_rehydration:
        # -- Branch A: rehydrate serialized Unstructured elements --
        # -- an empty `element_id` is no id, so the record gets one like any record without one --
        values = [
            {k: v for k, v in value.items() if k != "element_id"}
            if value.get("element_id") == ""
            else value
            for value in values
        ]
        elements = rehydrate_elements(values)
        # -- a rehydrated element keeps its serialized `last_modified` unless overridden --
        if metadata_last_modified:
            for element in elements:
                element.metadata.last_modified = metadata_last_modified
    else:
        # -- Branch B: arbitrary NDJSON, strictly one Text element per line value --
        elements = [Text(text=pretty_json_text(value)) for value in values]
        last_modified = metadata_last_modified or (
            get_last_modified_date(filename) if filename else None
        )
        for element in elements:
            element.metadata.last_modified = last_modified

    unique_element_ids = kwargs.get("unique_element_ids", False)
    if is_rehydration:
        is_without_id = [value.get("element_id") is None for value in values]
        _identify_records_without_ids(
            elements,
            is_without_id,
            filename=filename,
            metadata_filename=kwargs.get("metadata_filename"),
            assign_hash_ids=unique_element_ids is False,
        )
        _infer_parents_of_records_without_ids(elements, is_without_id)

    elements = _apply_chunking(
        elements,
        filename=filename,
        file=file,
        text=text,
        metadata_last_modified=metadata_last_modified,
        encoding=encoding,
        kwargs=kwargs,
    )

    if is_rehydration:
        # -- rehydrated elements keep the identity and source metadata they were serialized with,
        # -- like `partition_json()`: their ids, `filename` and `filetype` describe the source
        # -- document, not this NDJSON container. An explicit `metadata_filename` still applies.
        for element in elements:
            if element.metadata.attached_to_filename is None:
                add_element_metadata(
                    element,
                    filename=kwargs.get("metadata_filename"),
                    url=kwargs.get("url"),
                    text_as_html=kwargs.get("text_as_html"),
                )
        # -- chunks are new elements, so they get deterministic ids like any other chunks --
        if kwargs.get("chunking_strategy") is not None and unique_element_ids is False:
            elements = assign_and_map_hash_ids(elements)
        return elements

    elements = set_element_hierarchy(elements)
    for element in elements:
        if element.metadata.attached_to_filename is None:
            add_element_metadata(
                element,
                filename=kwargs.get("metadata_filename") or filename,
                filetype=FileType.NDJSON.mime_type,
                url=kwargs.get("url"),
                text_as_html=kwargs.get("text_as_html"),
            )
    if unique_element_ids is False:
        elements = assign_and_map_hash_ids(elements)
    return elements


def _identify_records_without_ids(
    elements: list[Element],
    is_without_id: list[bool],
    *,
    filename: Optional[str],
    metadata_filename: Optional[str],
    assign_hash_ids: bool,
) -> None:
    """Fill missing source metadata and give elements whose record had no `element_id` a stable id.

    A record such as `{"type": "Title", "text": "Report"}` is element-shaped but carries no id or
    source metadata. Any rehydrated element gets the NDJSON container's filename and file type
    where its own metadata has none; an explicit `metadata_filename` applies to an element without
    a supplied id in any case (and to every element later). An element without a supplied id then
    gets a deterministic hash id, computed over the whole element list as
    `assign_and_map_hash_ids()` does, so a record without its own filename gets the same id it got
    before supplied ids were preserved. Supplied ids, and so any `parent_id` that refers to one, are
    left as they are. With `unique_element_ids=True` these elements keep the random UUID they get
    otherwise.
    """
    for element, without_id in zip(elements, is_without_id):
        if element.metadata.attached_to_filename is not None:
            continue
        if (without_id and metadata_filename) or element.metadata.filename is None:
            add_element_metadata(element, filename=metadata_filename or filename)
        if element.metadata.filetype is None:
            element.metadata.filetype = FileType.NDJSON.mime_type

    if not assign_hash_ids:
        return

    # -- same sequence numbering as `assign_and_map_hash_ids()`, counted per page over all
    # -- elements, so a file of id-less records gets exactly the ids it got before --
    page_seq_counts: dict[int | None, int] = {}
    for element, without_id in zip(elements, is_without_id):
        page_number = element.metadata.page_number
        sequence_number = page_seq_counts.get(page_number, 0)
        page_seq_counts[page_number] = sequence_number + 1
        if without_id:
            element.id_to_hash(sequence_number)


def _infer_parents_of_records_without_ids(
    elements: list[Element], is_without_id: list[bool]
) -> None:
    """Infer `parent_id` for elements whose record had no `element_id`, as for any partitioner.

    Runs `set_element_hierarchy()` once every element has its final id, so inferred parents need
    no remapping. A record that supplied an id keeps its serialized `parent_id` exactly (including
    none). It usually still takes its place in the hierarchy and can be the inferred parent of a
    later record without an id, but `set_element_hierarchy()` skips it when its serialized
    `parent_id` names an element that does not appear earlier in the file, and a later record is
    then linked further up. A record without an id that carries its own `parent_id` keeps it.
    """
    serialized_parent_ids = [element.metadata.parent_id for element in elements]
    set_element_hierarchy(elements)
    for element, without_id, parent_id in zip(elements, is_without_id, serialized_parent_ids):
        if not without_id:
            element.metadata.parent_id = parent_id


def _apply_chunking(
    elements: list[Element],
    *,
    filename: Optional[str],
    file: Optional[IO[bytes]],
    text: Optional[str],
    metadata_last_modified: Optional[str],
    encoding: Optional[str],
    kwargs: dict[str, Any],
) -> list[Element]:
    """Apply the requested chunking strategy before final metadata processing."""
    call_args = {
        "filename": filename,
        "file": file,
        "text": text,
        "metadata_last_modified": metadata_last_modified,
        "encoding": encoding,
        **kwargs,
    }
    chunking_strategy = call_args.pop("chunking_strategy", None)
    if chunking_strategy is None:
        return elements

    return chunk(elements, chunking_strategy, **call_args)
