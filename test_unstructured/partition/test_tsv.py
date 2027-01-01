"""Test-suite for `unstructured.partition.tsv` module."""

from __future__ import annotations

import bz2
import csv
import gzip
import io
import lzma
import socket
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any, NoReturn

import pandas as pd
import pytest
from pytest_mock import MockFixture

from test_unstructured.partition.test_constants import (
    EXPECTED_TABLE,
    EXPECTED_TABLE_WITH_EMOJI,
    EXPECTED_TEXT,
    EXPECTED_TEXT_WITH_EMOJI,
    EXPECTED_TEXT_XLSX,
)
from test_unstructured.unit_utils import assert_round_trips_through_JSON, example_doc_path
from unstructured.chunking.base import TokenCounter
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Table
from unstructured.errors import UnprocessableEntityError
from unstructured.file_utils.encoding import EncodingDetectionWarning
from unstructured.partition import csv as csv_module
from unstructured.partition.auto import partition
from unstructured.partition.tsv import partition_tsv

EXPECTED_FILETYPE = "text/tsv"


@pytest.mark.parametrize(
    ("filename", "expected_text", "expected_table"),
    [
        ("stanley-cups.tsv", EXPECTED_TEXT, EXPECTED_TABLE),
        ("stanley-cups-with-emoji.tsv", EXPECTED_TEXT_WITH_EMOJI, EXPECTED_TABLE_WITH_EMOJI),
    ],
)
def test_partition_tsv_from_filename(filename: str, expected_text: str, expected_table: str):
    elements = partition_tsv(example_doc_path(filename), include_header=False)

    table = elements[0]
    assert table.text == expected_text
    assert table.metadata.text_as_html == expected_table
    assert table.metadata.filetype == EXPECTED_FILETYPE
    assert all(e.metadata.filename == filename for e in elements)


def test_partition_tsv_from_filename_with_metadata_filename():
    elements = partition_tsv(
        example_doc_path("stanley-cups.tsv"), metadata_filename="test", include_header=False
    )

    assert elements[0].text == EXPECTED_TEXT
    assert all(e.metadata.filename == "test" for e in elements)


@pytest.mark.parametrize(
    ("filename", "expected_text", "expected_table"),
    [
        ("stanley-cups.tsv", EXPECTED_TEXT, EXPECTED_TABLE),
        ("stanley-cups-with-emoji.tsv", EXPECTED_TEXT_WITH_EMOJI, EXPECTED_TABLE_WITH_EMOJI),
    ],
)
def test_partition_tsv_from_file(filename: str, expected_text: str, expected_table: str):
    with open(example_doc_path(filename), "rb") as f:
        elements = partition_tsv(file=f, include_header=False)

    table = elements[0]
    assert isinstance(table, Table)
    assert table.text == expected_text
    assert table.metadata.text_as_html == expected_table
    assert table.metadata.filetype == EXPECTED_FILETYPE
    assert all(e.metadata.filename is None for e in elements)


def test_partition_tsv_from_file_with_metadata_filename():
    with open(example_doc_path("stanley-cups.tsv"), "rb") as f:
        elements = partition_tsv(file=f, metadata_filename="test", include_header=False)

    assert elements[0].text == EXPECTED_TEXT
    assert all(element.metadata.filename == "test" for element in elements)


@pytest.mark.parametrize(
    ("codec", "rows"),
    [
        ("cp949", [["이름", "도시", "내용"], ["홍길동", "서울", "똠방각하 뷁 건강검진 결과 통보"]]),
        (
            "shift_jis",
            [["名前", "都市", "備考"], ["山田太郎", "東京都", "健康診断の結果を通知しました"]],
        ),
    ],
)
def test_partition_tsv_without_encoding_detects_a_legacy_code_page(
    codec: str, rows: list[list[str]], tmp_path: Path
):
    data = "".join("\t".join(row) + "\r\n" for row in rows * 20).encode(codec)
    path = tmp_path / "legacy.tsv"
    path.write_bytes(data)

    from_path = partition_tsv(str(path), include_header=True)
    from_file = partition_tsv(file=io.BytesIO(data), include_header=True)

    assert rows[1][2] in from_path[0].text
    assert from_file[0].text == from_path[0].text


@pytest.mark.parametrize("from_path", [True, False])
def test_partition_tsv_detects_legacy_encoding_after_first_mib(
    tmp_path: Path, from_path: bool, mocker: MockFixture
):
    # Keep enough Korean text in the tail for the detector to identify the code page.
    prefix = b"name\tcity\n" + (b"ASCII\t" + b"x" * 4096 + b"\n") * 256
    city = "서울 똠방각하 뷁 건강검진 결과 통보"
    tail = ("홍길동\t" + " ".join([city] * 130) + "\n") * 80
    data = prefix + tail.encode("cp949")
    path = tmp_path / "legacy.tsv"
    path.write_bytes(data)
    skipped = b"skip\tthis\n"
    stream = io.BytesIO(skipped + data)
    stream.seek(len(skipped))
    source: dict[str, Any] = {"filename": str(path)} if from_path else {"file": stream}
    detect = mocker.spy(csv_module, "detect_file_encoding")

    with pytest.warns(EncodingDetectionWarning):
        (table,) = partition_tsv(**source, include_header=True)

    assert table.text.startswith("name city\n\nASCII ")
    assert table.text.endswith(city)
    detect.assert_called_once_with(file=data)

    stream.seek(len(skipped))
    with pytest.raises(UnicodeDecodeError):
        partition_tsv(**source, include_header=True, encoding="utf-8")
    assert detect.call_count == 1


def test_partition_tsv_reads_with_the_given_encoding(tmp_path: Path):
    # -- valid as cp1252 and as cp949, so only the argument picks cp1252 --
    data = "name\tcity\r\nZoë\tKöln\r\n".encode("cp1252")
    path = tmp_path / "latin.tsv"
    path.write_bytes(data)

    assert partition_tsv(str(path), encoding="cp1252")[0].text == "name city\n\nZoë Köln"
    assert (
        partition_tsv(file=io.BytesIO(data), encoding="cp1252")[0].text == "name city\n\nZoë Köln"
    )


def test_partition_tsv_from_an_empty_file_produces_no_elements():
    elements = partition_tsv(file=io.BytesIO(b""))

    assert elements == []


def test_partition_tsv_from_a_file_of_only_blank_lines_produces_no_elements():
    elements = partition_tsv(file=io.BytesIO(b"\n\n  \n"))

    assert elements == []


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_tsv_from_file_path_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    mocker.patch(
        "unstructured.partition.tsv.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_tsv(example_doc_path("stanley-cups.tsv"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_tsv_from_file_gets_last_modified_None():
    with open(example_doc_path("stanley-cups.tsv"), "rb") as f:
        elements = partition_tsv(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_tsv_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.tsv.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_tsv(
        example_doc_path("stanley-cups.tsv"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_tsv_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    with open(example_doc_path("stanley-cups.tsv"), "rb") as f:
        elements = partition_tsv(file=f, metadata_last_modified=metadata_last_modified)

    assert elements[0].metadata.last_modified == metadata_last_modified


# ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["stanley-cups.tsv", "stanley-cups-with-emoji.tsv"])
def test_partition_tsv_with_json(filename: str):
    elements = partition_tsv(example_doc_path(filename), include_header=False)
    assert_round_trips_through_JSON(elements)


# NOTE (jennings) partition_tsv returns a single TableElement per sheet,
# so no adding tests for multiple languages like the other partitions
def test_partition_tsv_element_metadata_has_languages():
    filename = "example-docs/stanley-cups-with-emoji.tsv"
    elements = partition_tsv(filename=filename, include_header=False)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_tsv_header():
    elements = partition_tsv(
        example_doc_path("stanley-cups.tsv"), strategy="fast", include_header=True
    )

    table = elements[0]
    assert table.text == "Stanley Cups Unnamed: 1 Unnamed: 2\n\n" + EXPECTED_TEXT_XLSX
    assert table.metadata.text_as_html is not None
    assert "<table>" in table.metadata.text_as_html


def test_partition_tsv_supports_chunking_strategy_while_partitioning():
    elements = partition_tsv(filename=example_doc_path("stanley-cups.tsv"))
    chunks = chunk_by_title(elements, max_characters=9, combine_text_under_n_chars=0)

    chunk_elements = partition_tsv(
        example_doc_path("stanley-cups.tsv"),
        chunking_strategy="by_title",
        max_characters=9,
        combine_text_under_n_chars=0,
        include_header=False,
    )

    # The same chunks are returned if chunking elements or chunking during partitioning.
    assert chunk_elements == chunks


# -- cell-count limit ----------------------------------------------------------------------------


@pytest.mark.parametrize("from_file", [False, True])
def test_partition_tsv_rejects_a_wide_first_line_before_pandas_reads_it(
    from_file: bool, tmp_path: Path, mocker: MockFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CSV_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- Pandas pads every row out to the first line's 5,000 fields: 25M cells from 15KB --
    file_path = tmp_path / "ragged.tsv"
    file_path.write_text("h" + "\t" * 4999 + "\n" + "a\n" * 5000)
    read_csv_ = mocker.patch.object(pd, "read_csv")

    with pytest.raises(UnprocessableEntityError, match="rows x 5,000 columns"):
        if from_file:
            with open(file_path, "rb") as f:
                partition_tsv(file=f)
        else:
            partition_tsv(str(file_path))

    read_csv_.assert_not_called()


@pytest.mark.parametrize("from_file", [False, True])
def test_partition_tsv_partitions_a_file_at_the_cell_limit(
    from_file: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CSV_MAX_CELLS", "6")
    file_path = tmp_path / "table.tsv"
    file_path.write_text("a\tb\tc\n1\t2\n")

    if from_file:
        with open(file_path, "rb") as f:
            elements = partition_tsv(file=f)
    else:
        elements = partition_tsv(str(file_path))

    assert [e.text for e in elements] == ["a b c\n\n1 2"]


def test_partition_tsv_reads_a_field_larger_than_the_csv_module_field_limit(tmp_path: Path):
    # -- the `csv` module's default field limit is 128 KiB; Pandas has none --
    file_path = tmp_path / "big-field.tsv"
    file_path.write_text("a\t" + "x" * 200_000 + "\n")

    (table,) = partition_tsv(str(file_path))

    assert table.text == "a " + "x" * 200_000


def test_partition_tsv_decompresses_a_compressed_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    file_path = tmp_path / "table.tsv.gz"
    with gzip.open(file_path, "wb") as f:
        f.write(b"a\tb\n1\t2\n")

    (table,) = partition_tsv(str(file_path))

    assert table.text == "a b\n\n1 2"

    # -- the size check measures the decompressed content --
    monkeypatch.setenv("CSV_MAX_CELLS", "3")
    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_tsv(str(file_path))


@pytest.mark.parametrize("suffix", [".bz2", ".xz", ".zip", ".tar", ".tar.gz"])
def test_partition_tsv_reads_a_single_file_archive_or_compressed_file_by_its_name(
    tmp_path: Path, suffix: str
):
    # -- the file is opened before Pandas sees it, so its name alone says how to decompress it --
    data = b"a\tb\n1\t2\n"
    file_path = tmp_path / f"table.tsv{suffix}"
    if suffix == ".zip":
        with zipfile.ZipFile(file_path, "w") as archive:
            archive.writestr("table.tsv", data)
    elif suffix.startswith(".tar"):
        with tarfile.open(file_path, "w" + suffix[4:].replace(".", ":")) as archive:
            member = tarfile.TarInfo("table.tsv")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    else:
        file_path.write_bytes({".bz2": bz2.compress, ".xz": lzma.compress}[suffix](data))

    (table,) = partition_tsv(str(file_path))

    assert table.text == "a b\n\n1 2"


@pytest.mark.parametrize(
    "filename",
    [
        "http://127.0.0.1:1/documents/stanley-cups.tsv",
        "https://example.com/documents/stanley-cups.tsv.gz",
        "s3://unstructured-test/tsv/stanley-cups.tsv",
        "file:///nonexistent/stanley-cups.tsv",
    ],
)
def test_partition_tsv_looks_up_a_URL_filename_locally_and_never_fetches_it(
    monkeypatch: pytest.MonkeyPatch, mocker: MockFixture, filename: str
):
    # -- Pandas fetches a URL it is given as a string; it is never given one --
    get_handle_ = mocker.spy(csv_module, "get_handle")

    # -- and an HTTP or S3 fetch would resolve its host first --
    def no_network(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("partition_tsv() reached for the network")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    with pytest.raises(FileNotFoundError, match=r"HTTP\(S\) address as `url` to `partition\(\)`"):
        partition_tsv(filename)
    get_handle_.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="':' is not allowed in a Windows file name")
def test_partition_tsv_reads_a_local_file_whose_name_looks_like_a_URL(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockFixture
):
    file_path = tmp_path / "https:" / "example.com" / "table.tsv.gz"
    file_path.parent.mkdir(parents=True)
    with gzip.open(file_path, "wb") as f:
        f.write(b"a\tb\n1\t2\n")
    monkeypatch.chdir(tmp_path)
    get_handle_ = mocker.spy(csv_module, "get_handle")

    (table,) = partition_tsv("https://example.com/table.tsv.gz")

    assert table.text == "a b\n\n1 2"
    assert table.metadata.filename == "table.tsv.gz"
    # -- Pandas gets the opened file, never the name --
    assert get_handle_.call_count >= 2
    assert all(isinstance(c.args[0], io.BufferedReader) for c in get_handle_.call_args_list)


def test_partition_tsv_reads_a_stream_that_cannot_seek():
    class Pipe(io.RawIOBase):
        def __init__(self, data: bytes):
            self._data = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def seekable(self) -> bool:
            return False

        def readinto(self, buffer: Any) -> int:
            chunk = self._data.read(len(buffer))
            buffer[: len(chunk)] = chunk
            return len(chunk)

    (table,) = partition_tsv(file=io.BufferedReader(Pipe(b"a\tb\n1\t2\n")))

    assert table.text == "a b\n\n1 2"


@pytest.mark.parametrize("prefix", [b"", b"a\tb\n1\t2\n"])
def test_partition_tsv_rejects_a_read_that_would_block(prefix: bytes):
    class NonBlockingStream(io.RawIOBase):
        def read(self, size: int = -1) -> bytes | None:
            return next(chunks)

    chunks = iter([prefix, None] if prefix else [None])
    with NonBlockingStream() as stream:
        with pytest.raises(ValueError, match="read would block"):
            partition_tsv(file=stream)
        assert not stream.closed


def test_partition_tsv_counts_every_implicit_index_column_before_pandas_reads(
    tmp_path: Path, mocker: MockFixture, monkeypatch: pytest.MonkeyPatch
):
    # -- a 1-field header, a 100-field first data row (99 implicit-index columns) and a ragged
    # -- tail: Pandas builds 1,002 rows x 100 columns --
    file_path = tmp_path / "index.tsv"
    file_path.write_text("h\n" + "\t".join(f"v{i}" for i in range(100)) + "\n" + "a\n" * 1000)
    monkeypatch.setenv("CSV_MAX_CELLS", str(1002 * 100 - 1))
    read_csv_ = mocker.patch.object(pd, "read_csv")

    with pytest.raises(UnprocessableEntityError, match="100 columns"):
        partition_tsv(str(file_path), include_header=True)

    read_csv_.assert_not_called()


def test_partition_tsv_keeps_data_rows_wider_than_the_header_within_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CSV_MAX_CELLS", raising=False)
    file_path = tmp_path / "index.tsv"
    file_path.write_text("h\n" + "x\ty\tz\n" + "a\n" * 3)

    (table,) = partition_tsv(str(file_path), include_header=True)

    # -- Pandas alone makes "x" and "y" index names and each "a" a row index, leaving "h z" --
    assert table.text == "h Unnamed: 1 Unnamed: 2\n\nx y z\n\na\n\na\n\na"


# -- `infer_table_structure` ---------------------------------------------------------------------


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_tsv_from_filename_infer_table_structure(infer_table_structure: bool):
    elements = partition_tsv(
        example_doc_path("stanley-cups.tsv"), infer_table_structure=infer_table_structure
    )

    has_text_as_html = elements[0].metadata.text_as_html is not None
    assert has_text_as_html == infer_table_structure


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_tsv_via_partition_respects_infer_table_structure(infer_table_structure: bool):
    elements = partition(
        example_doc_path("stanley-cups.tsv"), infer_table_structure=infer_table_structure
    )

    has_text_as_html = elements[0].metadata.text_as_html is not None
    assert has_text_as_html == infer_table_structure


def test_partition_tsv_with_html_disabled_and_token_overlap():
    pytest.importorskip("tiktoken")
    raw = b"a\t" + b"x" * 10_000 + b"\n"
    chunks = partition_tsv(
        file=io.BytesIO(raw),
        infer_table_structure=False,
        chunking_strategy="basic",
        max_tokens=100,
        tokenizer="cl100k_base",
        overlap=20,
    )

    assert len(chunks) > 1
    assert all(c.metadata.text_as_html is None for c in chunks)
    assert chunks[0].text.startswith("a x")
    assert all(set(c.text).issubset({"a", " ", "x"}) for c in chunks)
    assert "a" in chunks[0].text
    assert sum(c.text.count("x") for c in chunks) >= 10_000


def test_partition_auto_tsv_with_html_disabled_and_token_overlap():
    pytest.importorskip("tiktoken")
    raw = b"a\t" + b"x" * 10_000 + b"\n"
    chunks = partition(
        file=io.BytesIO(raw),
        metadata_filename="table.tsv",
        infer_table_structure=False,
        chunking_strategy="basic",
        max_tokens=100,
        tokenizer="cl100k_base",
        overlap=20,
    )

    assert len(chunks) > 1
    assert all(c.metadata.text_as_html is None for c in chunks)
    assert chunks[0].text.startswith("a x")
    assert all(set(c.text).issubset({"a", " ", "x"}) for c in chunks)
    assert "a" in chunks[0].text
    assert sum(c.text.count("x") for c in chunks) >= 10_000


# -- bounded token-chunking work for text-only tables --------------------------------------------


def _instrument_tokenizer_work(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record [call-count, measured-characters] of the tokenizer used while chunking."""
    original_count = TokenCounter.count
    work = [0, 0]

    def counting_count(self: TokenCounter, text: str) -> int:
        work[0] += 1
        work[1] += len(text)
        return original_count(self, text)

    monkeypatch.setattr(TokenCounter, "count", counting_count)
    return work


def test_partition_tsv_html_disabled_bounds_token_measurement_work(monkeypatch: pytest.MonkeyPatch):
    """Chunking a separator-dense text-only table performs bounded tokenizer work per chunk."""
    tiktoken = pytest.importorskip("tiktoken")
    row_count = 20_000
    raw = b"a\tb\n" * row_count
    work = _instrument_tokenizer_work(monkeypatch)

    chunks = partition_tsv(
        file=io.BytesIO(raw),
        infer_table_structure=False,
        chunking_strategy="basic",
        max_tokens=100,
        tokenizer="cl100k_base",
        overlap=0,
    )

    # -- the ordered payload survives and every chunk stays within the token budget --
    assert len(chunks) > 1
    assert " ".join(chunk.text for chunk in chunks).split() == ["a", "b"] * row_count
    encode = tiktoken.get_encoding("cl100k_base").encode
    assert all(len(encode(chunk.text)) <= 100 for chunk in chunks)
    # -- tokenizer work stays bounded per chunk instead of growing with the table length --
    assert work[0] <= 30 * len(chunks)
    assert work[1] <= 40 * len(raw)


def test_partition_tsv_html_disabled_bounds_byte_conversion_work():
    """Chunking a text-only table must not convert the unread suffix to bytes per chunk."""
    import cProfile
    import pstats

    pytest.importorskip("tiktoken")
    row_count = 20_000
    raw = b"a\tb\n" * row_count

    profile = cProfile.Profile()
    profile.enable()
    try:
        chunks = partition_tsv(
            file=io.BytesIO(raw),
            infer_table_structure=False,
            chunking_strategy="basic",
            max_tokens=100,
            tokenizer="cl100k_base",
            overlap=0,
        )
    finally:
        profile.disable()

    assert len(chunks) > 1
    encode_entry = next(
        (
            value
            for func_name, value in pstats.Stats(profile).stats.items()
            if func_name[0] == "~" and "method 'encode' of 'str' objects" in func_name[2]
        ),
        None,
    )
    # -- sanity: per-chunk work (element-id hashing) does convert chunk-sized strings -- #
    assert encode_entry is not None
    encode_callers = list(encode_entry[4])
    # -- a per-chunk UTF-8 conversion of the unread suffix is quadratic at a fixed budget, --
    # -- so the chunking splitter itself must not convert strings to bytes at all -- #
    assert not any(caller[0].endswith("unstructured/chunking/base.py") for caller in encode_callers)


# -- shared vocabulary bound across HTML cell splitters -----------------------------------------


def test_partition_tsv_html_cells_share_one_vocabulary_traversal(monkeypatch: pytest.MonkeyPatch):
    """Oversized HTML cells must not each re-traverse the tokenizer vocabulary."""
    tiktoken = pytest.importorskip("tiktoken")
    import unstructured.chunking.base as chunking_base

    original_decode = tiktoken.Encoding.decode_single_token_bytes
    decode_calls = [0]

    def counting_decode_single_token_bytes(self, token: int) -> bytes:
        decode_calls[0] += 1
        return original_decode(self, token)

    monkeypatch.setattr(
        tiktoken.Encoding, "decode_single_token_bytes", counting_decode_single_token_bytes
    )

    def traversal_calls_for(row_count: int) -> int:
        chunking_base._max_token_bytes_for_encoding.cache_clear()
        decode_calls[0] = 0
        raw = (b"id\t" + b"a!" * 200 + b"\n") * row_count
        chunks = partition_tsv(
            file=io.BytesIO(raw),
            chunking_strategy="basic",
            max_tokens=100,
            tokenizer="gpt2",
        )
        assert chunks
        return decode_calls[0]

    few_rows = traversal_calls_for(5)
    many_rows = traversal_calls_for(50)

    assert few_rows > 0
    # -- the bound is per encoding, so adding oversized cells adds no vocabulary work -- #
    assert many_rows == few_rows


@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize("via_partition", [False, True])
def test_partition_tsv_html_disabled_many_short_rows_keeps_ordered_payload(
    chunking_strategy: str, via_partition: bool
):
    """Both entry points and both chunking strategies preserve the payload of a dense table."""
    tiktoken = pytest.importorskip("tiktoken")
    row_count = 2_000
    raw = b"a\tb\n" * row_count
    chunking_kwargs: dict[str, Any] = {
        "infer_table_structure": False,
        "chunking_strategy": chunking_strategy,
        "max_tokens": 100,
        "tokenizer": "cl100k_base",
        "overlap": 0,
    }

    if via_partition:
        chunks = partition(file=io.BytesIO(raw), metadata_filename="table.tsv", **chunking_kwargs)
    else:
        chunks = partition_tsv(file=io.BytesIO(raw), **chunking_kwargs)

    assert len(chunks) > 1
    assert all(chunk.metadata.text_as_html is None for chunk in chunks)
    assert " ".join(chunk.text for chunk in chunks).split() == ["a", "b"] * row_count
    encode = tiktoken.get_encoding("cl100k_base").encode
    assert all(len(encode(chunk.text)) <= 100 for chunk in chunks)


def test_partition_tsv_reads_each_cell_as_written(tmp_path: Path):
    file_path = tmp_path / "cells.tsv"
    file_path.write_text("name\tqty\tstatus\nPen\t12\tN/A\nInk\t\tNULL\n")

    element = partition_tsv(str(file_path), include_header=True)[0]

    assert element.text == "name qty status\n\nPen 12 N/A\n\nInk NULL"


def test_partition_tsv_reads_a_line_break_in_a_quoted_cell_as_whitespace_not_an_escape():
    data = b'name\tnote\nBob\t"line one\nline two"\n'

    element = partition_tsv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "name note\n\nBob line one line two"
    assert element.metadata.text_as_html == (
        "<table><tr><td>name</td><td>note</td></tr>"
        "<tr><td>Bob</td><td>line one line two</td></tr></table>"
    )


def test_partition_tsv_reads_a_repeated_header_label_as_written(tmp_path: Path):
    file_path = tmp_path / "repeated-labels.tsv"
    file_path.write_text("name\tname\tage\nAlice\tBob\t30\n")

    element = partition_tsv(str(file_path), include_header=True)[0]

    assert element.text == "name name age\n\nAlice Bob 30"
    assert element.metadata.text_as_html == (
        "<table><tr><td>name</td><td>name</td><td>age</td></tr>"
        "<tr><td>Alice</td><td>Bob</td><td>30</td></tr></table>"
    )


def test_partition_tsv_keeps_a_multiline_quoted_header_cell_whole(tmp_path: Path):
    # -- the first line alone is not the whole header record, so the labels are left as read
    # -- and no text of the header cell that spans lines is lost --
    file_path = tmp_path / "multiline-header.tsv"
    file_path.write_text('name\tname\t"address\nline"\n1\t2\t3\n')

    element = partition_tsv(str(file_path), include_header=True)[0]

    assert element.text == "name name.1 address line\n\n1 2 3"


def test_partition_tsv_keeps_an_empty_header_record_off_the_data_rows(tmp_path: Path):
    # -- a line of only tabs is a header record of empty cells, not a blank line, so its
    # -- "Unnamed" labels are not replaced by the values of the first data row --
    file_path = tmp_path / "empty-header.tsv"
    file_path.write_text("\t\nA\tA\n")

    element = partition_tsv(str(file_path), include_header=True)[0]

    assert element.text == "Unnamed: 0 Unnamed: 1\n\nA A"


def test_partition_tsv_restores_labels_whatever_the_ambient_field_size_limit(
    tmp_path: Path,
):
    # -- the header record is split for restoration without the csv module, so a field past
    # -- the ambient field-size limit no longer leaves Pandas' renamed labels standing, and the
    # -- table text does not depend on whether an earlier partition raised that limit --
    file_path = tmp_path / "long-header-field.tsv"
    file_path.write_text('name\tname\t"' + "x" * 2048 + '"\n1\t2\t3\n')

    ambient_limit = csv.field_size_limit()
    csv.field_size_limit(1024)
    try:
        element_at_a_low_limit = partition_tsv(str(file_path), include_header=True)[0]
    finally:
        csv.field_size_limit(ambient_limit)
    element_at_the_ambient_limit = partition_tsv(str(file_path), include_header=True)[0]

    assert element_at_a_low_limit.text.startswith("name name ")
    assert element_at_a_low_limit.text.endswith("\n\n1 2 3")
    assert element_at_a_low_limit.text == element_at_the_ambient_limit.text
    assert (
        element_at_a_low_limit.metadata.text_as_html
        == element_at_the_ambient_limit.metadata.text_as_html
    )


def test_partition_tsv_leaves_labels_alone_when_a_blank_prefix_is_too_long_to_peek(
    tmp_path: Path,
):
    # -- the header line is peeked within a bounded chunk budget, so a header further behind a
    # -- blank prefix than that is not peeked and its labels stay as Pandas wrote them --
    file_path = tmp_path / "long-blank-prefix.tsv"
    file_path.write_text("\n" * (2 * 1024 * 1024) + "name\tname\tage\nA\tB\t30\n")

    element = partition_tsv(str(file_path), include_header=True)[0]

    assert element.text == "name name.1 age\n\nA B 30"


@pytest.mark.parametrize("include_header", [False, True])
def test_partition_tsv_keeps_every_field_of_a_record_wider_than_the_first(include_header: bool):
    data = b"name\tqty\napple\t3\t\npear\t5\tred\n"

    element = partition_tsv(file=io.BytesIO(data), include_header=include_header)[0]

    header_text = "name qty Unnamed: 2" if include_header else "name qty"
    assert element.text == f"{header_text}\n\napple 3\n\npear 5 red"


def test_partition_tsv_reads_a_header_of_one_cell_of_only_spaces():
    data = b'"  "\nA,B\n'

    element = partition_tsv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "A,B"
    assert element.metadata.text_as_html == "<table><tr><td/></tr><tr><td>A,B</td></tr></table>"


def test_partition_tsv_keeps_a_sep_line():
    # -- the delimiter of a TSV file is always a tab, so only `partition_csv()` reads this line --
    element = partition_tsv(file=io.BytesIO(b"sep=;\nA\tB\n1\t2\n"))[0]

    assert element.text == "sep=;\n\nA B\n\n1 2"
