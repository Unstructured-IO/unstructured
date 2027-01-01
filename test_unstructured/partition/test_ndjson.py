"""Test-suite for `unstructured.partition.ndjson` module."""

from __future__ import annotations

import io
import json
import os
import pathlib
import tempfile
from types import SimpleNamespace
from typing import Any, Iterable

import pytest
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    default_recursion_limit,
    example_doc_path,
    json_parses_deeper_than_it_pretty_prints,
)
from unstructured.chunking import register_chunking_strategy
from unstructured.documents.elements import (
    CompositeElement,
    Element,
    ElementMetadata,
    NarrativeText,
    TableChunk,
    Text,
    Title,
    assign_and_map_hash_ids,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.common import json_partitioning
from unstructured.partition.email import partition_email
from unstructured.partition.html import partition_html
from unstructured.partition.ndjson import partition_ndjson
from unstructured.partition.text import partition_text
from unstructured.partition.xml import partition_xml
from unstructured.staging.base import elements_to_dicts, elements_to_ndjson

DIRECTORY = pathlib.Path(__file__).parent.resolve()

is_in_docker = os.path.exists("/.dockerenv")

test_files = [
    "fake-text.txt",
    "fake-html.html",
    "eml/fake-email.eml",
]

is_in_docker = os.path.exists("/.dockerenv")


def test_it_chunks_elements_when_a_chunking_strategy_is_specified():
    chunks = partition_ndjson(
        example_doc_path("spring-weather.html.ndjson"),
        chunking_strategy="basic",
        max_characters=1500,
    )

    assert len(chunks) == 9
    assert all(isinstance(ch, CompositeElement) for ch in chunks)


@pytest.mark.parametrize("filename", test_files)
def test_partition_ndjson_from_filename(filename: str):
    path = example_doc_path(filename)
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)

    with tempfile.TemporaryDirectory() as tmpdir:
        _filename = os.path.basename(filename)
        test_path = os.path.join(tmpdir, _filename + ".ndjson")
        elements_to_ndjson(elements, filename=test_path)
        test_elements = partition_ndjson(filename=test_path)

    assert len(elements) > 0
    assert len(str(elements[0])) > 0

    assert len(elements) == len(test_elements)
    for i in range(len(elements)):
        assert elements[i] == test_elements[i]
        assert elements[i].metadata.filename == filename.split("/")[-1]


@pytest.mark.parametrize("filename", test_files)
def test_partition_ndjson_from_filename_with_metadata_filename(filename: str):
    path = example_doc_path(filename)
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)

    with tempfile.TemporaryDirectory() as tmpdir:
        _filename = os.path.basename(filename)
        test_path = os.path.join(tmpdir, _filename + ".ndjson")
        elements_to_ndjson(elements, filename=test_path)
        test_elements = partition_ndjson(filename=test_path, metadata_filename="test")

    assert len(test_elements) > 0
    assert len(str(test_elements[0])) > 0
    assert all(element.metadata.filename == "test" for element in test_elements)


@pytest.mark.parametrize("filename", test_files)
def test_partition_ndjson_from_file(filename: str):
    path = example_doc_path(filename)
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)

    with tempfile.TemporaryDirectory() as tmpdir:
        _filename = os.path.basename(filename)
        test_path = os.path.join(tmpdir, _filename + ".ndjson")
        elements_to_ndjson(elements, filename=test_path)
        with open(test_path, "rb") as f:
            test_elements = partition_ndjson(file=f)

    assert len(elements) > 0
    assert len(str(elements[0])) > 0
    assert len(elements) == len(test_elements)
    for i in range(len(elements)):
        assert elements[i] == test_elements[i]
        assert elements[i].metadata.filename == filename.split("/")[-1]


@pytest.mark.parametrize("filename", test_files)
def test_partition_ndjson_from_file_with_metadata_filename(filename: str):
    path = example_doc_path(filename)
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)
    with tempfile.TemporaryDirectory() as tmpdir:
        _filename = os.path.basename(filename)
        test_path = os.path.join(tmpdir, _filename + ".ndjson")
        elements_to_ndjson(elements, filename=test_path)
        with open(test_path, "rb") as f:
            test_elements = partition_ndjson(file=f, metadata_filename="test")

    for i in range(len(test_elements)):
        assert test_elements[i].metadata.filename == "test"


@pytest.mark.parametrize("filename", test_files)
def test_partition_ndjson_from_text(filename: str):
    path = example_doc_path(filename)
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)

    with tempfile.TemporaryDirectory() as tmpdir:
        _filename = os.path.basename(filename)
        test_path = os.path.join(tmpdir, _filename + ".ndjson")
        elements_to_ndjson(elements, filename=test_path)
        with open(test_path) as f:
            text = f.read()
        test_elements = partition_ndjson(text=text)

    assert len(elements) > 0
    assert len(str(elements[0])) > 0
    assert len(elements) == len(test_elements)
    for i in range(len(elements)):
        assert elements[i] == test_elements[i]
        assert elements[i].metadata.filename == filename.split("/")[-1]


def test_partition_ndjson_raises_with_none_specified():
    with pytest.raises(ValueError):
        partition_ndjson()


def test_partition_ndjson_works_with_empty_string():
    assert partition_ndjson(text="") == []


def test_partition_ndjson_works_with_a_blank_lines_only_file():
    # -- the file= route reaches the no-parsed-values guard (text="" is caught earlier) --
    assert partition_ndjson(file=io.BytesIO(b"\n  \n")) == []


@pytest.mark.parametrize(
    "arguments", [{"text": ""}, {"text": " \n"}, {"file": io.BytesIO(b"\n  \n")}]
)
def test_partition_ndjson_rejects_an_unknown_chunking_strategy_for_empty_input(arguments):
    # -- empty input still goes through chunking dispatch, so a bad strategy is not swallowed --
    with pytest.raises(ValueError, match="unrecognized chunking strategy 'unknown'"):
        partition_ndjson(**arguments, chunking_strategy="unknown")


@pytest.mark.parametrize(
    "arguments",
    [{"text": ""}, {"text": " \n"}, {"filename": "", "text": ""}, {"file": io.BytesIO(b"\n \n")}],
)
def test_partition_ndjson_passes_empty_input_to_a_registered_custom_chunker(arguments):
    received: list[list[Element]] = []

    def capture(elements: Iterable[Element], **kwargs: Any) -> list[Element]:
        received.append(list(elements))
        return []

    register_chunking_strategy("ndjson-empty-input", capture)

    assert partition_ndjson(**arguments, chunking_strategy="ndjson-empty-input") == []
    assert received == [[]]


def test_partition_ndjson_emits_Text_element_for_an_empty_object_line():
    # -- arbitrary NDJSON yields one `Text` element per line, even when the line is `{}` --
    assert partition_ndjson(text="{}") == [Text(text="{}")]


def test_partition_ndjson_emits_Text_element_for_an_empty_array_line():
    assert partition_ndjson(text="[]") == [Text(text="[]")]


def test_partition_ndjson_raises_with_too_many_specified():
    path = example_doc_path("fake-text.txt")
    elements = []
    filetype = FileType.from_extension(os.path.splitext(path)[1])
    if filetype == FileType.TXT:
        elements = partition_text(filename=path)
    if filetype == FileType.HTML:
        elements = partition_html(filename=path)
    if filetype == FileType.XML:
        elements = partition_xml(filename=path)
    if filetype == FileType.EML:
        elements = partition_email(filename=path)

    with tempfile.TemporaryDirectory() as tmpdir:
        test_path = os.path.join(tmpdir, "fake-text.txt.ndjson")
        elements_to_ndjson(elements, filename=test_path)
        with open(test_path, "rb") as f:
            text = f.read().decode("utf-8")

    with pytest.raises(ValueError):
        partition_ndjson(filename=test_path, file=f)

    with pytest.raises(ValueError):
        partition_ndjson(filename=test_path, text=text)

    with pytest.raises(ValueError):
        partition_ndjson(file=f, text=text)

    with pytest.raises(ValueError):
        partition_ndjson(filename=test_path, file=f, text=text)


# -- .metadata.last_modified ---------------------------------------------------------------------


@pytest.mark.parametrize("source_last_modified", ["2001-02-03T04:05:06", None])
@pytest.mark.parametrize("metadata_last_modified", [None, "2020-07-05T09:24:28"])
def test_partition_ndjson_from_serialized_file_preserves_source_timestamp_unless_overridden(
    tmp_path: pathlib.Path,
    mocker: MockFixture,
    source_last_modified,
    metadata_last_modified,
):
    """Rehydration preserves stored or absent timestamps unless explicitly overridden."""
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.ndjson.get_last_modified_date",
        return_value=filesystem_last_modified,
    )
    path = str(tmp_path / "serialized.ndjson")
    originals = [
        Text(text, metadata=ElementMetadata(last_modified=source_last_modified))
        for text in ("First source paragraph", "Second source paragraph")
    ]
    elements_to_ndjson(originals, filename=path)

    elements = partition_ndjson(filename=path, metadata_last_modified=metadata_last_modified)

    assert [e.text for e in elements] == [e.text for e in originals]
    expected = metadata_last_modified or source_last_modified
    assert all(e.metadata.last_modified == expected for e in elements)


@pytest.mark.parametrize("metadata_last_modified", [None, "2020-07-05T09:24:28"])
def test_partition_ndjson_from_arbitrary_file_uses_filesystem_timestamp_unless_overridden(
    tmp_path: pathlib.Path, mocker: MockFixture, metadata_last_modified
):
    """Ordinary records receive the container timestamp or an explicit override."""
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.ndjson.get_last_modified_date",
        return_value=filesystem_last_modified,
    )
    path = tmp_path / "records.ndjson"
    path.write_text('{"customer": "first"}\n{"customer": "second"}\n', encoding="utf-8")

    elements = partition_ndjson(filename=str(path), metadata_last_modified=metadata_last_modified)

    assert [json.loads(e.text) for e in elements] == [
        {"customer": "first"},
        {"customer": "second"},
    ]
    expected = metadata_last_modified or filesystem_last_modified
    assert all(e.metadata.last_modified == expected for e in elements)


def test_partition_ndjson_from_file_gets_last_modified_None():
    with open(example_doc_path("spring-weather.html.ndjson"), "rb") as f:
        elements = partition_ndjson(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_ndjson_from_text_gets_last_modified_None():
    with open(example_doc_path("spring-weather.html.ndjson")) as f:
        text = f.read()

    elements = partition_ndjson(text=text)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_ndjson_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.ndjson.get_last_modified_date",
        return_value=filesystem_last_modified,
    )

    elements = partition_ndjson(
        example_doc_path("spring-weather.html.ndjson"),
        metadata_last_modified=metadata_last_modified,
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_ndjson_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("spring-weather.html.ndjson"), "rb") as f:
        elements = partition_ndjson(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_ndjson_from_text_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("spring-weather.html.ndjson")) as f:
        text = f.read()

    elements = partition_ndjson(text=text, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_partition_ndjson_links_a_text_to_a_title_with_another_page_name():
    elements = [
        Title(
            "Introduction",
            element_id="0",
            metadata=ElementMetadata(page_name="Chapter 1", filetype="text/plain"),
        ),
        Text(
            "More on this",
            element_id="1",
            metadata=ElementMetadata(page_name="Chapter 2", filetype="text/plain"),
        ),
        Text("No page name", element_id="2"),
    ]

    title, *texts = partition_ndjson(text=elements_to_ndjson(elements))

    assert title.metadata.parent_id is None
    assert [e.metadata.parent_id for e in texts] == [title.id, title.id]


@pytest.mark.parametrize("file_type", [FileType.XLS, FileType.XLSX])
def test_partition_ndjson_does_not_link_an_element_to_a_title_on_another_worksheet(
    file_type: FileType,
):
    elements = [
        Title(
            "Notes on sales",
            element_id="0",
            metadata=ElementMetadata(page_name="Sales", filetype=file_type.mime_type),
        ),
        Text(
            "Employees",
            element_id="1",
            metadata=ElementMetadata(page_name="Staff", filetype=file_type.mime_type),
        ),
    ]

    title, text = partition_ndjson(text=elements_to_ndjson(elements))

    assert title.metadata.parent_id is None
    assert text.metadata.parent_id is None


def test_partition_ndjson_raises_with_invalid_json():
    text = '[{"hi": "there"}]]'
    with pytest.raises(ValueError):
        partition_ndjson(text=text)


# -- arbitrary (non-element-schema) NDJSON -------------------------------------------------------


def it_partitions_arbitrary_ndjson_into_one_Text_element_per_line_in_line_order():
    text = '{"sku": "A-100", "qty": 3}\n{"sku": "B-200", "qty": 1}\n{"sku": "C-300", "qty": 7}\n'

    elements = partition_ndjson(text=text)

    assert elements == [
        Text(text='{\n  "qty": 3,\n  "sku": "A-100"\n}'),
        Text(text='{\n  "qty": 1,\n  "sku": "B-200"\n}'),
        Text(text='{\n  "qty": 7,\n  "sku": "C-300"\n}'),
    ]


def and_it_keeps_an_array_valued_line_as_a_single_Text_element():
    # -- one `Text` per line even when the line is an array; NDJSON mode never explodes a line
    # -- into one element per array item the way JSON mode does for an all-object array --
    elements = partition_ndjson(text='[{"a": 1}, {"b": 2}]\n')

    assert elements == [Text(text='[\n  {\n    "a": 1\n  },\n  {\n    "b": 2\n  }\n]')]


def and_it_skips_blank_lines():
    text = '{"sku": "A-100"}\n\n   \n{"sku": "B-200"}\n'

    elements = partition_ndjson(text=text)

    assert len(elements) == 2
    assert all(isinstance(e, Text) for e in elements)
    assert '"sku": "A-100"' in elements[0].text
    assert '"sku": "B-200"' in elements[1].text


def and_it_partitions_an_arbitrary_ndjson_file_from_disk():
    elements = partition_ndjson(example_doc_path("arbitrary-records.ndjson"))

    assert len(elements) == 3
    assert all(isinstance(e, Text) for e in elements)
    assert "Watering Can" in elements[1].text


def it_still_raises_when_the_file_contains_a_malformed_line():
    text = '{"sku": "A-100"}\nnot-json\n{"sku": "B-200"}\n'

    with pytest.raises(ValueError):
        partition_ndjson(text=text)


def it_still_rehydrates_serialized_element_ndjson_rather_than_partitioning_it():
    elements = partition_ndjson(example_doc_path("simple.ndjson"))

    assert elements[0] == Title(text="These are a few of my favorite things:")


def and_it_rehydrates_element_shaped_lines_including_a_TableChunk_line():
    # -- TableChunk is special-cased (like CheckBox) in both the shape predicate and
    # -- `elements_from_dicts()`, so serialized chunker output rehydrates with classes
    # -- preserved rather than the TableChunk line being silently dropped --
    text = (
        '{"type": "Title", "text": "Regional Sales"}\n'
        '{"type": "TableChunk", "text": "Region Total",'
        ' "metadata": {"table_id": "t-1", "chunk_index": 0}}\n'
    )

    elements = partition_ndjson(text=text)

    assert [type(e) for e in elements] == [Title, TableChunk]
    assert elements[1].text == "Region Total"
    assert elements[1].metadata.table_id == "t-1"


def and_it_keeps_the_embeddings_of_rehydrated_elements():
    serialized = elements_to_ndjson(
        [
            Title("Intro", embeddings=[0.1, 0.2, 0.3]),
            Text("Hello there.", embeddings=[0.4, 0.5, 0.6]),
        ]
    )

    elements = partition_ndjson(text=serialized)

    assert [e.embeddings for e in elements] == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]


def it_chunks_arbitrary_ndjson_when_a_chunking_strategy_is_specified():
    chunks = partition_ndjson(text='{"hi": "there"}\n', chunking_strategy="basic")

    assert len(chunks) == 1
    assert all(isinstance(chunk, CompositeElement) for chunk in chunks)


# -- element-shaped line discrimination ----------------------------------------------------------


def it_raises_ValueError_when_an_element_shaped_line_has_corrupt_metadata():
    # -- an element-shaped line that cannot rehydrate raises loudly, never leaking low-level
    # -- exceptions like `zlib.error` --
    line = json.dumps({"type": "Title", "text": "x", "metadata": {"orig_elements": "aGVsbG8="}})

    with pytest.raises(ValueError, match="could not be reconstructed"):
        partition_ndjson(text=line + "\n")


def it_partitions_mixed_element_and_arbitrary_lines_all_as_Text_one_per_line():
    # -- a file mixing element-shaped and arbitrary lines partitions whole as arbitrary NDJSON;
    # -- no partial rehydration that silently drops the arbitrary lines --
    text = '{"type": "Title", "text": "x"}\n{"foo": "bar"}\n'

    elements = partition_ndjson(text=text)

    assert len(elements) == 2
    assert all(isinstance(e, Text) for e in elements)
    assert '"type": "Title"' in elements[0].text
    assert '"foo": "bar"' in elements[1].text


def it_partitions_a_line_with_an_unhashable_type_value_as_arbitrary_ndjson():
    # -- `type` holding a non-str (here unhashable) value must not crash the shape predicate --
    elements = partition_ndjson(text='{"type": ["Title"], "text": "x"}\n')

    assert len(elements) == 1
    assert isinstance(elements[0], Text)
    assert '"Title"' in elements[0].text


def it_raises_ValueError_on_a_deeply_nested_line_rather_than_RecursionError():
    with pytest.raises(ValueError, match="Not a valid ndjson"):
        partition_ndjson(text="[" * 200000)


@pytest.mark.parametrize("payload", ["NaN", "Infinity", "-Infinity", '{"x": NaN}'])
def it_rejects_non_standard_json_constants_on_a_line(payload: str):
    # -- a line with NaN/Infinity is not valid JSON, even though json.loads accepts it --
    with pytest.raises(ValueError, match="Not a valid ndjson"):
        partition_ndjson(text=payload + "\n")


def and_it_raises_ValueError_when_a_valid_line_is_too_deep_to_pretty_print():
    # -- some interpreters parse nesting deeper than json.dumps() can pretty-print,
    # -- so a valid line can still fail pretty-printing; that surfaces as ValueError too --
    text = "[" * 5000 + "1" + "]" * 5000

    with default_recursion_limit():
        if not json_parses_deeper_than_it_pretty_prints(text):
            pytest.skip("this interpreter cannot parse deeper JSON than it can pretty-print")
        with pytest.raises(ValueError, match="nested too deeply"):
            partition_ndjson(text=text)


def and_it_raises_ValueError_when_pretty_printing_a_valid_line_exceeds_the_recursion_limit(
    mocker: MockFixture,
):
    json_module = SimpleNamespace(dumps=mocker.Mock(side_effect=RecursionError))
    mocker.patch.object(json_partitioning, "json", json_module)

    with pytest.raises(ValueError, match="nested too deeply"):
        partition_ndjson(text='{"make": "Fabrikam", "specs": [1, 2]}\n')


# -- file= routing --------------------------------------------------------------------------------


def it_partitions_arbitrary_lines_from_a_file_like_object():
    file = io.BytesIO(b'{"sku": "A-100"}\n{"sku": "B-200"}\n')

    elements = partition_ndjson(file=file)

    assert len(elements) == 2
    assert all(isinstance(e, Text) for e in elements)
    assert '"sku": "A-100"' in elements[0].text
    assert '"sku": "B-200"' in elements[1].text


# -- encoding -------------------------------------------------------------------------------------


def it_honors_an_explicit_encoding_for_a_non_utf8_file():
    # -- a UTF-16 payload is unreadable as UTF-8, so an ignored `encoding=` argument surfaces as
    # -- UnicodeDecodeError rather than as a wrong result --
    payload = '{"sku": "A-100"}\n{"sku": "B-200"}\n'
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "utf16.ndjson")
        with open(path, "w", encoding="utf-16") as f:
            f.write(payload)

        elements = partition_ndjson(filename=path, encoding="utf-16")

    assert len(elements) == 2
    assert '"sku": "A-100"' in elements[0].text


def it_honors_an_explicit_encoding_for_a_non_utf8_file_like_object():
    payload = '{"sku": "A-100"}\n{"sku": "B-200"}\n'.encode("utf-16")

    elements = partition_ndjson(file=io.BytesIO(payload), encoding="utf-16")

    assert len(elements) == 2
    assert '"sku": "A-100"' in elements[0].text


# -- valid UTF-8 must survive detection ------------------------------------------------------------

# A run of zero-width spaces is valid UTF-8 that `charset_normalizer.detect()` reports as CP932
# with high confidence. Decoding it that way still yields parseable NDJSON, so a detection-first
# reader would silently replace the text instead of failing -- assert the exact string, because an
# ASCII-only assertion passes straight through the corruption.
_ZWS_TEXT = "A\u200bB\u200bC\u200bD\u200bE\u200bF\u200bG\u200bH"
_ZWS_ELEMENT = {
    "type": "NarrativeText",
    "element_id": "eb2b8e2b7f8f4f0f9e0e1a2b3c4d5e6f",
    "text": _ZWS_TEXT,
    "metadata": {},
}


def it_preserves_valid_utf8_that_detection_would_read_as_another_codec():
    payload = json.dumps(_ZWS_ELEMENT, ensure_ascii=False).encode("utf-8")

    elements = partition_ndjson(file=io.BytesIO(payload))

    assert elements[0].text == _ZWS_TEXT


def and_it_preserves_that_text_when_reading_from_a_filename_too():
    payload = json.dumps(_ZWS_ELEMENT, ensure_ascii=False).encode("utf-8")
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "zws.ndjson")
        with open(path, "wb") as f:
            f.write(payload)

        elements = partition_ndjson(filename=path)

    assert elements[0].text == _ZWS_TEXT


# -- non-ASCII text in arbitrary NDJSON ------------------------------------------------------------

_NON_ASCII_RECORD = {"title": "東京の天気", "city": "São Paulo", "mood": "🙂"}
_NON_ASCII_RECORD_TEXT = '{\n  "city": "São Paulo",\n  "mood": "🙂",\n  "title": "東京の天気"\n}'


@pytest.mark.parametrize("ensure_ascii", [False, True])
def it_keeps_non_ASCII_characters_in_the_text_of_arbitrary_lines(ensure_ascii: bool):
    # -- the same text whether a line holds the UTF-8 characters or the escapes that
    # -- `json.dumps()` writes by default --
    line = json.dumps(_NON_ASCII_RECORD, ensure_ascii=ensure_ascii)

    elements = partition_ndjson(file=io.BytesIO(f"{line}\n{line}\n".encode("utf-8")))

    assert [e.text for e in elements] == [_NON_ASCII_RECORD_TEXT, _NON_ASCII_RECORD_TEXT]


def and_it_keeps_them_when_reading_arbitrary_lines_from_a_filename(tmp_path: pathlib.Path):
    path = tmp_path / "records.ndjson"
    path.write_bytes(f"{json.dumps(_NON_ASCII_RECORD, ensure_ascii=False)}\n".encode("utf-8"))

    elements = partition_ndjson(filename=str(path))

    assert [e.text for e in elements] == [_NON_ASCII_RECORD_TEXT]


def it_partitions_an_arbitrary_line_holding_a_lone_surrogate_escape():
    # -- UTF-8 cannot encode a lone surrogate, so it stays escaped and the element id, hashed
    # -- from the UTF-8 bytes of the text, can still be computed --
    value = {"city": "São Paulo", "key": chr(0xD800)}

    elements = partition_ndjson(text=f"{json.dumps(value)}\n")

    assert len(elements) == 1
    assert json.loads(elements[0].text) == value


# -- Unicode line separators inside JSON strings --------------------------------------------------

# -- JSON allows U+0085, U+2028 and U+2029 unescaped inside a string, so they don't end a line --
_UNICODE_LINE_SEPARATORS = [chr(0x85), chr(0x2028), chr(0x2029)]


@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def it_keeps_a_line_whole_when_a_string_in_it_holds_a_Unicode_line_separator(separator: str):
    lines = [json.dumps({"key": f"a{separator}b"}, ensure_ascii=False), json.dumps({"key": "c"})]

    elements = partition_ndjson(text="\n".join(lines))

    assert [json.loads(e.text) for e in elements] == [{"key": f"a{separator}b"}, {"key": "c"}]


@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def and_its_elements_round_trip_through_NDJSON_written_without_escapes(separator: str):
    elements = partition_ndjson(text=json.dumps({"key": f"a{separator}b"}))
    ndjson = "\n".join(
        json.dumps(element_dict, ensure_ascii=False) for element_dict in elements_to_dicts(elements)
    )

    rehydrated = partition_ndjson(text=ndjson)

    assert [e.text for e in rehydrated] == [e.text for e in elements]


def it_still_splits_lines_on_a_lone_carriage_return():
    elements = partition_ndjson(text='{"key": "a"}\r{"key": "b"}\r')

    assert [json.loads(e.text) for e in elements] == [{"key": "a"}, {"key": "b"}]


@pytest.mark.parametrize("line_feed", ["", "\n"], ids=["alone", "before-LF"])
@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def it_accepts_a_Unicode_line_separator_between_records(separator: str, line_feed: str):
    delimiter = separator + line_feed

    elements = partition_ndjson(text=f'{{"key": "a"}}{delimiter}{{"key": "b"}}{delimiter}')

    assert [json.loads(e.text) for e in elements] == [{"key": "a"}, {"key": "b"}]


@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def but_it_rejects_them_when_one_of_the_records_is_not_valid_JSON(separator: str):
    with pytest.raises(ValueError, match="Not a valid ndjson"):
        partition_ndjson(text=f'{{"key": "a"}}{separator}{{"key": ')


# -- the file-like contract ------------------------------------------------------------------------


def it_accepts_a_text_stream_and_passes_the_decoded_string_through():
    elements = partition_ndjson(file=io.StringIO(json.dumps(_ZWS_ELEMENT, ensure_ascii=False)))

    assert elements[0].text == _ZWS_TEXT


def it_reads_a_binary_stream_from_its_current_position():
    payload = json.dumps(_ZWS_ELEMENT, ensure_ascii=False).encode("utf-8")
    stream = io.BytesIO(b"leading-bytes" + payload)
    stream.seek(len(b"leading-bytes"))

    elements = partition_ndjson(file=stream)

    assert elements[0].text == _ZWS_TEXT


def it_accepts_a_temporary_file_wrapper():
    payload = json.dumps(_ZWS_ELEMENT, ensure_ascii=False).encode("utf-8")
    with tempfile.TemporaryFile() as f:
        f.write(payload)
        f.seek(0)

        elements = partition_ndjson(file=f)

    assert elements[0].text == _ZWS_TEXT


# -- positional-argument compatibility ---------------------------------------------------------


def it_keeps_metadata_last_modified_as_the_fourth_positional_argument():
    # -- inserting a parameter ahead of `metadata_last_modified` would silently rebind existing
    # -- four-positional-argument calls --
    elements = partition_ndjson(None, None, json.dumps(_ZWS_ELEMENT), "2020-01-02T03:04:05")

    assert elements[0].metadata.last_modified == "2020-01-02T03:04:05"


# -- rehydrated element identity -----------------------------------------------------------------


def _serialized_source_elements() -> list[Element]:
    return partition_html(
        text="<h1>Report</h1><p>The first paragraph.</p><p>The second paragraph.</p>",
        metadata_filename="report.html",
        unique_element_ids=True,
    )


def _identity(elements: list[Element]) -> list[tuple[str, str | None, str | None, str | None]]:
    return [
        (e.id, e.metadata.parent_id, e.metadata.filename, e.metadata.filetype) for e in elements
    ]


@pytest.mark.parametrize("source", ["filename", "file", "text"])
def it_preserves_ids_and_source_metadata_of_rehydrated_elements(
    source: str, tmp_path: pathlib.Path
):
    originals = _serialized_source_elements()
    path = tmp_path / "report.ndjson"
    elements_to_ndjson(originals, filename=str(path))

    if source == "filename":
        elements = partition_ndjson(filename=str(path))
    elif source == "file":
        with open(path, "rb") as f:
            elements = partition_ndjson(file=f)
    else:
        elements = partition_ndjson(text=path.read_text())

    assert _identity(elements) == _identity(originals)
    assert all(e.metadata.filetype == FileType.HTML.mime_type for e in elements)


def it_rehydrates_the_same_elements_as_partition_json(tmp_path: pathlib.Path):
    from unstructured.partition.json import partition_json
    from unstructured.staging.base import elements_to_json

    originals = _serialized_source_elements()
    ndjson_path, json_path = tmp_path / "e.ndjson", tmp_path / "e.json"
    elements_to_ndjson(originals, filename=str(ndjson_path))
    elements_to_json(originals, filename=str(json_path))

    assert _identity(partition_ndjson(filename=str(ndjson_path))) == _identity(
        partition_json(filename=str(json_path))
    )


def it_applies_an_explicit_metadata_filename_without_changing_rehydrated_ids():
    originals = _serialized_source_elements()

    elements = partition_ndjson(
        text=elements_to_ndjson(originals), metadata_filename="renamed.html"
    )

    assert [(e.id, e.metadata.parent_id) for e in elements] == [
        (e.id, e.metadata.parent_id) for e in originals
    ]
    assert all(e.metadata.filename == "renamed.html" for e in elements)


def it_still_labels_arbitrary_ndjson_records_with_the_ndjson_container_metadata(
    tmp_path: pathlib.Path,
):
    path = tmp_path / "records.ndjson"
    path.write_text('{"customer": "first"}\n{"customer": "second"}\n', encoding="utf-8")

    elements = partition_ndjson(filename=str(path))

    assert all(e.metadata.filename == "records.ndjson" for e in elements)
    assert all(e.metadata.filetype == FileType.NDJSON.mime_type for e in elements)
    assert len({e.id for e in elements}) == 2
    assert partition_ndjson(filename=str(path))[0].id == elements[0].id


_ID_LESS_RECORDS = (
    '{"type": "Title", "text": "Report"}\n'
    '{"type": "NarrativeText", "text": "The first paragraph."}\n'
    '{"type": "NarrativeText", "text": "The first paragraph."}\n'
)


def it_gives_records_without_ids_the_same_stable_ids_and_container_metadata_as_before(
    tmp_path: pathlib.Path,
):
    path = tmp_path / "records.ndjson"
    path.write_text(_ID_LESS_RECORDS, encoding="utf-8")
    # -- the ids these records got before supplied ids were preserved: hashes of the elements
    # -- labeled with the container's filename --
    expected = assign_and_map_hash_ids(
        [
            Title("Report", metadata=ElementMetadata(filename="records.ndjson")),
            NarrativeText(
                "The first paragraph.", metadata=ElementMetadata(filename="records.ndjson")
            ),
            NarrativeText(
                "The first paragraph.", metadata=ElementMetadata(filename="records.ndjson")
            ),
        ]
    )

    first_run = partition_ndjson(filename=str(path))
    second_run = partition_ndjson(filename=str(path))

    assert [e.id for e in first_run] == [e.id for e in expected]
    assert [e.id for e in second_run] == [e.id for e in first_run]
    assert len({e.id for e in first_run}) == 3
    assert all(e.metadata.filename == "records.ndjson" for e in first_run)
    assert all(e.metadata.filetype == FileType.NDJSON.mime_type for e in first_run)


@pytest.mark.parametrize("source", ["file", "text"])
def it_gives_records_without_ids_stable_ids_for_file_and_text_input(
    source: str, tmp_path: pathlib.Path
):
    path = tmp_path / "records.ndjson"
    path.write_text(_ID_LESS_RECORDS, encoding="utf-8")

    def partition() -> list[Element]:
        if source == "file":
            with open(path, "rb") as f:
                return partition_ndjson(file=f)
        return partition_ndjson(text=path.read_text())

    first_run, second_run = partition(), partition()

    assert [e.id for e in second_run] == [e.id for e in first_run]
    assert len({e.id for e in first_run}) == 3
    assert all(e.metadata.filetype == FileType.NDJSON.mime_type for e in first_run)


def it_keeps_supplied_ids_and_gives_stable_ids_to_records_without_one_in_a_mixed_file(
    tmp_path: pathlib.Path,
):
    records = [
        {
            "type": "Title",
            "element_id": "supplied-title",
            "text": "Report",
            "metadata": {"filename": "report.html", "filetype": "text/html"},
        },
        # -- an id-less child of a supplied-id parent --
        {
            "type": "NarrativeText",
            "text": "No id here.",
            "metadata": {"parent_id": "supplied-title"},
        },
        {
            "type": "NarrativeText",
            "element_id": "supplied-paragraph",
            "text": "Has an id.",
            "metadata": {"parent_id": "supplied-title", "filename": "report.html"},
        },
        {"type": "ListItem", "text": "Also no id."},
    ]
    path = tmp_path / "mixed.ndjson"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    first_run = partition_ndjson(filename=str(path))
    second_run = partition_ndjson(filename=str(path))

    assert [e.id for e in second_run] == [e.id for e in first_run]
    assert first_run[0].id == "supplied-title"
    assert first_run[2].id == "supplied-paragraph"
    assert len({e.id for e in first_run}) == 4
    # -- serialized parent references are kept, and a record without an id or a `parent_id` gets an
    # -- inferred parent like any partitioned element: the list item falls under the title --
    assert [e.metadata.parent_id for e in first_run] == [
        None,
        "supplied-title",
        "supplied-title",
        "supplied-title",
    ]
    # -- supplied source metadata is kept, missing source metadata falls back to the container --
    assert [(e.metadata.filename, e.metadata.filetype) for e in first_run] == [
        ("report.html", "text/html"),
        ("mixed.ndjson", FileType.NDJSON.mime_type),
        ("report.html", FileType.NDJSON.mime_type),
        ("mixed.ndjson", FileType.NDJSON.mime_type),
    ]


def it_infers_parent_ids_for_records_without_ids():
    elements = partition_ndjson(
        text='{"type": "Title", "text": "Report"}\n{"type": "NarrativeText", "text": "Body."}\n'
    )

    title, paragraph = elements
    assert title.metadata.parent_id is None
    assert paragraph.metadata.parent_id == title.id


def it_keeps_the_serialized_parent_id_of_records_with_ids_even_when_none():
    records = [
        {"type": "Title", "element_id": "title", "text": "Report"},
        # -- serialized without a parent; one is not inferred for it --
        {"type": "NarrativeText", "element_id": "paragraph", "text": "Body."},
        {"type": "NarrativeText", "text": "No id."},
    ]

    elements = partition_ndjson(text="".join(json.dumps(r) + "\n" for r in records))

    assert [e.metadata.parent_id for e in elements] == [None, None, "title"]


@pytest.mark.parametrize("unique_element_ids", [False, True])
def it_treats_an_empty_element_id_as_missing(unique_element_ids: bool):
    text = (
        '{"type": "NarrativeText", "element_id": "", "text": "First."}\n'
        '{"type": "NarrativeText", "element_id": "", "text": "Second."}\n'
    )

    elements = partition_ndjson(text=text, unique_element_ids=unique_element_ids)

    assert all(e.id for e in elements)
    assert len({e.id for e in elements}) == 2
    if not unique_element_ids:
        assert [e.id for e in partition_ndjson(text=text)] == [e.id for e in elements]


@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
def it_gives_chunks_of_rehydrated_elements_stable_ids_and_the_source_filename(
    chunking_strategy: str, tmp_path: pathlib.Path
):
    path = tmp_path / "report.ndjson"
    elements_to_ndjson(_serialized_source_elements(), filename=str(path))

    first_run = partition_ndjson(filename=str(path), chunking_strategy=chunking_strategy)
    second_run = partition_ndjson(filename=str(path), chunking_strategy=chunking_strategy)

    assert first_run
    assert all(isinstance(c, CompositeElement) for c in first_run)
    assert [c.id for c in second_run] == [c.id for c in first_run]
    assert all(c.metadata.filename == "report.html" for c in first_run)
    assert all(c.metadata.filetype == FileType.HTML.mime_type for c in first_run)
