# pyright: reportPrivateUsage=false

from __future__ import annotations

import bz2
import collections
import csv
import gzip
import io
import itertools
import lzma
import os
import random
import socket
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import IO, Any, NoReturn, cast

import pandas as pd
import pytest
from pytest_mock import MockFixture

from test_unstructured.partition.test_constants import (
    EXPECTED_TABLE,
    EXPECTED_TABLE_SEMICOLON_DELIMITER,
    EXPECTED_TABLE_WITH_EMOJI,
    EXPECTED_TABLE_WITH_LINE_DELIMITER,
    EXPECTED_TEXT,
    EXPECTED_TEXT_SEMICOLON_DELIMITER,
    EXPECTED_TEXT_WITH_EMOJI,
    EXPECTED_TEXT_WITH_LINE_DELIMITER,
    EXPECTED_TEXT_XLSX,
)
from test_unstructured.unit_utils import (
    FixtureRequest,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
    skip_if_parser_drops_control_characters,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Table
from unstructured.errors import UnprocessableEntityError
from unstructured.file_utils.encoding import EncodingDetectionWarning
from unstructured.partition import csv as csv_module
from unstructured.partition.auto import partition
from unstructured.partition.csv import (
    _CsvPartitioningContext,
    _first_record_width,
    _LoneCarriageReturnReader,
    _read_whole_lines,
    check_cell_count,
    partition_csv,
    read_delimited_text,
)
from unstructured.partition.tsv import partition_tsv
from unstructured.partition.utils.constants import UNSTRUCTURED_INCLUDE_DEBUG_METADATA

EXPECTED_FILETYPE = "text/csv"


def test_partition_csv_without_encoding_reads_the_utf_16_file_by_its_byte_order_mark():
    elements = partition_csv(example_doc_path("stanley-cups-utf-16.csv"))

    assert elements[0].text == EXPECTED_TEXT


@pytest.mark.parametrize(
    ("encoding", "rows"),
    [
        (
            "cp949",
            [
                ["이름", "기관", "내용"],
                ["홍길동", "국민건강보험공단", "건강검진 결과를 통보했습니다"],
            ],
        ),
        (
            "shift_jis",
            [["名前", "都市", "備考"], ["山田太郎", "東京都", "健康診断の結果を通知しました"]],
        ),
    ],
)
def test_partition_csv_without_encoding_detects_a_legacy_code_page(
    encoding: str, rows: list[list[str]], tmp_path: Path
):
    data = "".join(",".join(row) + "\r\n" for row in rows * 20).encode(encoding)
    path = tmp_path / "legacy.csv"
    path.write_bytes(data)

    from_path = partition_csv(str(path), include_header=True)
    from_file = partition_csv(file=io.BytesIO(data), include_header=True)

    assert rows[1][2] in from_path[0].text
    assert from_file[0].text == from_path[0].text


@pytest.mark.parametrize("from_path", [True, False])
def test_partition_csv_detects_legacy_encoding_after_first_mib(
    tmp_path: Path, from_path: bool, mocker: MockFixture
):
    # Keep enough Korean text in the tail for the detector to identify the code page.
    prefix = b"name,city\n" + (b"ASCII," + b"x" * 4096 + b"\n") * 256
    city = "서울 똠방각하 뷁 건강검진 결과 통보"
    tail = ("홍길동," + " ".join([city] * 130) + "\n") * 80
    data = prefix + tail.encode("cp949")
    path = tmp_path / "legacy.csv"
    path.write_bytes(data)
    stream = io.BytesIO(data)
    stream.seek(1)
    source: dict[str, Any] = {"filename": str(path)} if from_path else {"file": stream}
    detect = mocker.spy(csv_module, "detect_file_encoding")

    with pytest.warns(EncodingDetectionWarning):
        (table,) = partition_csv(**source, include_header=True)

    assert table.text.startswith("name city\n\nASCII ")
    assert table.text.endswith(city)
    detect.assert_called_once_with(file=data)
    if not from_path:
        assert stream.tell() == 0

    with pytest.raises(UnicodeDecodeError):
        partition_csv(**source, include_header=True, encoding="utf-8")
    assert detect.call_count == 1


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_partition_csv_without_encoding_reads_utf_16_records(codec: str, newline: str):
    # -- binary lines split a UTF-16 "\n" between its two bytes, so the sniffer has to decode the
    # -- sample as one text --
    data = ("\ufeff" + newline.join(["a,b", "1,2", "3,4", "가,😀"]) + newline).encode(codec)

    (table,) = partition_csv(file=io.BytesIO(data))

    assert table.text == "a b\n\n1 2\n\n3 4\n\n가 😀"


def test_partition_csv_detects_encoding_from_a_sample_that_splits_a_surrogate_pair(
    monkeypatch: pytest.MonkeyPatch,
):
    # -- BOM, "a", "," then the first half of the surrogate pair of "😀": the sample ends mid
    # -- character but the file goes on, so the cut is not an error --
    monkeypatch.setattr(csv_module, "_ENCODING_SAMPLE_BYTES", 8)
    data = "\ufeffa,😀\n1,2\n".encode("utf-16-le")

    assert csv_module.detect_delimited_text_encoding(io.BytesIO(data)) == "utf-16"
    assert partition_csv(file=io.BytesIO(data))[0].text == "a 😀\n\n1 2"


def test_partition_csv_detects_encoding_through_short_reads():
    class OneByteReads(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(1 if size is None or size < 0 else min(size, 1))

    data = "이름,내용\r\n홍길동,똠방각하 뷁\r\n".encode("cp949")

    assert (csv_module.detect_delimited_text_encoding(OneByteReads(data)) or "").lower() == "cp949"
    assert partition_csv(file=OneByteReads(data))[0].text == "이름 내용\n\n홍길동 똠방각하 뷁"


def test_partition_csv_rejects_an_oversized_file_without_reading_it_all(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CSV_MAX_CELLS", "50")
    data = b"a,b\n" + b"1,2\n" * 1_000_000
    n_bytes_read = 0

    class CountingBytesIO(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal n_bytes_read
            chunk = super().read(size)
            n_bytes_read += len(chunk)
            return chunk

    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(file=CountingBytesIO(data))

    assert n_bytes_read <= csv_module._ENCODING_SAMPLE_BYTES + 4 * csv_module._CSV_CHUNK_CHARS


def test_partition_csv_rejects_an_oversized_compressed_file_without_decompressing_it_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CSV_MAX_CELLS", "50")
    file_path = tmp_path / "table.csv.gz"
    with gzip.open(file_path, "wb") as f:
        f.write(b"a,b\n" + b"1,2\n" * 1_000_000)
    n_bytes_read = 0
    gzip_read = gzip.GzipFile.read

    def counting_read(self: gzip.GzipFile, size: int | None = -1) -> bytes:
        nonlocal n_bytes_read
        chunk = gzip_read(self, size)
        n_bytes_read += len(chunk)
        return chunk

    monkeypatch.setattr(gzip.GzipFile, "read", counting_read)

    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(str(file_path))

    assert n_bytes_read <= csv_module._ENCODING_SAMPLE_BYTES + 4 * csv_module._CSV_CHUNK_CHARS


@pytest.mark.parametrize(
    "content_type", ["text/plain; charset=utf-8", "application/octet-stream; charset=utf-8"]
)
def test_partition_preserves_csv_detection_with_generic_upload_type(
    content_type: str, mocker: MockFixture
):
    # Keep the MIME guess independent of the installed libmagic version.
    mocker.patch("unstructured.file_utils.filetype._FileTypeDetectionContext.mime_type", "text/csv")
    with open(example_doc_path("stanley-cups.csv"), "rb") as f:
        elements = partition(file=io.BytesIO(f.read()), content_type=content_type)

    (table,) = elements
    assert isinstance(table, Table)
    assert table.metadata.text_as_html == EXPECTED_TABLE
    assert table.metadata.filetype is None


@pytest.mark.parametrize(
    ("filename", "expected_text", "expected_table"),
    [
        ("stanley-cups.csv", EXPECTED_TEXT, EXPECTED_TABLE),
        ("stanley-cups-with-emoji.csv", EXPECTED_TEXT_WITH_EMOJI, EXPECTED_TABLE_WITH_EMOJI),
        (
            "table-semicolon-delimiter.csv",
            EXPECTED_TEXT_SEMICOLON_DELIMITER,
            EXPECTED_TABLE_SEMICOLON_DELIMITER,
        ),
        (
            "csv-with-line-delimiter.csv",
            EXPECTED_TEXT_WITH_LINE_DELIMITER,
            EXPECTED_TABLE_WITH_LINE_DELIMITER,
        ),
    ],
)
def test_partition_csv_from_filename(filename: str, expected_text: str, expected_table: str):
    f_path = f"example-docs/{filename}"
    elements = partition_csv(filename=f_path)

    assert elements[0].text == expected_text
    assert elements[0].metadata.text_as_html == expected_table
    assert elements[0].metadata.filetype == EXPECTED_FILETYPE
    assert elements[0].metadata.filename == filename


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_csv_from_filename_infer_table_structure(infer_table_structure: bool):
    f_path = "example-docs/stanley-cups.csv"
    elements = partition_csv(filename=f_path, infer_table_structure=infer_table_structure)

    table_element_has_text_as_html_field = (
        hasattr(elements[0].metadata, "text_as_html")
        and elements[0].metadata.text_as_html is not None
    )
    assert table_element_has_text_as_html_field == infer_table_structure


def test_partition_csv_from_filename_with_metadata_filename():
    elements = partition_csv(example_doc_path("stanley-cups.csv"), metadata_filename="test")

    assert elements[0].text == EXPECTED_TEXT
    assert elements[0].metadata.filename == "test"


def test_partition_csv_with_encoding():
    elements = partition_csv(example_doc_path("stanley-cups-utf-16.csv"), encoding="utf-16")

    assert elements[0].text == EXPECTED_TEXT


@pytest.mark.parametrize(
    ("filename", "expected_text", "expected_table"),
    [
        ("stanley-cups.csv", EXPECTED_TEXT, EXPECTED_TABLE),
        ("stanley-cups-with-emoji.csv", EXPECTED_TEXT_WITH_EMOJI, EXPECTED_TABLE_WITH_EMOJI),
    ],
)
def test_partition_csv_from_file(filename: str, expected_text: str, expected_table: str):
    f_path = f"example-docs/{filename}"
    with open(f_path, "rb") as f:
        elements = partition_csv(file=f)
    assert elements[0].text == expected_text
    assert isinstance(elements[0], Table)
    assert elements[0].metadata.text_as_html == expected_table
    assert elements[0].metadata.filetype == EXPECTED_FILETYPE
    assert elements[0].metadata.filename is None
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"csv"}


def test_partition_csv_from_file_with_metadata_filename():
    with open(example_doc_path("stanley-cups.csv"), "rb") as f:
        elements = partition_csv(file=f, metadata_filename="test")

    assert elements[0].text == EXPECTED_TEXT
    assert elements[0].metadata.filename == "test"


def test_partition_csv_from_an_empty_file_produces_no_elements():
    elements = partition_csv(file=io.BytesIO(b""))

    assert elements == []


def test_partition_csv_from_a_file_of_only_blank_lines_produces_no_elements():
    elements = partition_csv(file=io.BytesIO(b"\n\n  \n"))

    assert elements == []


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_csv_from_file_path_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.csv.get_last_modified_date",
        return_value=filesystem_last_modified,
    )

    elements = partition_csv(example_doc_path("stanley-cups.csv"))

    assert elements[0].metadata.last_modified == filesystem_last_modified


def test_partition_csv_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    metadata_last_modified = "2020-07-05T09:24:28"

    mocker.patch(
        "unstructured.partition.csv.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_csv(
        example_doc_path("stanley-cups.csv"), metadata_last_modified=metadata_last_modified
    )

    assert elements[0].metadata.last_modified == metadata_last_modified


def test_partition_csv_from_file_gets_last_modified_None():
    with open(example_doc_path("stanley-cups.csv"), "rb") as f:
        elements = partition_csv(file=f)

    assert elements[0].metadata.last_modified is None


def test_partition_csv_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    with open(example_doc_path("stanley-cups.csv"), "rb") as f:
        elements = partition_csv(file=f, metadata_last_modified=metadata_last_modified)

    assert elements[0].metadata.last_modified == metadata_last_modified


# ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["stanley-cups.csv", "stanley-cups-with-emoji.csv"])
def test_partition_csv_with_json(filename: str):
    elements = partition_csv(filename=example_doc_path(filename))
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_to_partition_csv_non_default():
    filename = "example-docs/stanley-cups.csv"

    elements = partition_csv(filename=filename)
    chunk_elements = partition_csv(
        filename,
        chunking_strategy="by_title",
        max_characters=9,
        combine_text_under_n_chars=0,
        include_header=False,
    )
    chunks = chunk_by_title(elements, max_characters=9, combine_text_under_n_chars=0)
    assert chunk_elements != elements
    assert chunk_elements == chunks


@pytest.mark.parametrize(
    ("infer_table_structure", "max_characters", "expected_texts"),
    [
        (
            False,
            60,
            [
                "Item Description Qty\n\nWidget A Standard size 10",
                "Widget B Large size 20\n\nGadget C Compact model 30",
                "Gadget D Heavy duty 40",
            ],
        ),
        (
            True,
            45,
            [
                "Item Description Qty",
                "Widget A Standard size 10",
                "Widget B Large size 20",
                "Gadget C Compact model 30",
                "Gadget D Heavy duty 40",
            ],
        ),
    ],
)
def test_partition_csv_text_only_chunking_keeps_row_boundaries(
    infer_table_structure: bool, max_characters: int, expected_texts: list[str]
):
    data = (
        b"Item,Description,Qty\n"
        b"Widget A,Standard size,10\n"
        b"Widget B,Large size,20\n"
        b"Gadget C,Compact model,30\n"
        b"Gadget D,Heavy duty,40\n"
    )
    chunks = partition_csv(
        file=io.BytesIO(data),
        infer_table_structure=infer_table_structure,
        chunking_strategy="basic",
        max_characters=max_characters,
    )

    assert [c.text for c in chunks] == expected_texts
    assert all(c.metadata.text_as_html is None for c in chunks)


# NOTE (jennings) partition_csv returns a single TableElement per sheet,
# so leaving off additional tests for multiple languages like the other partitions
def test_partition_csv_element_metadata_has_languages():
    filename = "example-docs/stanley-cups.csv"
    elements = partition_csv(filename=filename, strategy="fast", include_header=False)
    assert elements[0].metadata.languages == ["eng"]


def test_partition_csv_respects_languages_arg():
    filename = "example-docs/stanley-cups.csv"
    elements = partition_csv(
        filename=filename, strategy="fast", languages=["deu"], include_header=False
    )
    assert elements[0].metadata.languages == ["deu"]


def test_partition_csv_header():
    elements = partition_csv(
        example_doc_path("stanley-cups.csv"), strategy="fast", include_header=True
    )

    table = elements[0]
    assert table.text == "Stanley Cups Unnamed: 1 Unnamed: 2\n\n" + EXPECTED_TEXT_XLSX
    assert table.metadata.text_as_html is not None


# -- cell-count limit ----------------------------------------------------------------------------


def test_partition_csv_rejects_a_wide_first_line_before_pandas_reads_it(
    tmp_path: Path, mocker: MockFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CSV_MAX_CELLS", raising=False)  # -- default limit of 5M cells --
    # -- Pandas pads every row out to the first line's 5,000 fields: 25M cells from 15KB --
    file_path = tmp_path / "ragged.csv"
    file_path.write_text("h" + "," * 4999 + "\n" + "a\n" * 5000)
    read_csv_ = mocker.patch.object(pd, "read_csv")

    with pytest.raises(UnprocessableEntityError, match="rows x 5,000 columns"):
        partition_csv(str(file_path))

    read_csv_.assert_not_called()


@pytest.mark.parametrize("from_file", [False, True])
@pytest.mark.parametrize(
    ("content", "n_measured_cells"),
    [
        # -- the context's restricted sniffer gives up on this one, so the delimiter is sniffed
        # -- from the first line --
        ("h" + "," * 99 + "\n" + "a\n" * 99, 100 * 100),
        # -- every line ending counts as a row, so the blank line makes this 4 rows (Pandas
        # -- reads 3): the measure is an upper bound --
        ("a;b;c\n1;2\n\n4\n", 3 * 4),
        # -- single-column file, read as one column --
        ("a\nb\nc\nd\n", 4 * 1),
        ('"x,\ny",z\n1\n', 2 * 2),  # -- quoted delimiter and newline start no field or row --
        ("a,b\r\nc,d\re,f", 3 * 2),  # -- "\r\n", "\r" and an unterminated last line --
    ],
)
def test_partition_csv_limits_the_cells_the_file_spans(
    content: str,
    n_measured_cells: int,
    from_file: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    file_path = tmp_path / "table.csv"
    file_path.write_bytes(content.encode())

    def partition():
        if from_file:
            with open(file_path, "rb") as f:
                return partition_csv(file=f)
        return partition_csv(str(file_path))

    monkeypatch.setenv("CSV_MAX_CELLS", str(n_measured_cells))
    assert len(partition()) == 1

    monkeypatch.setenv("CSV_MAX_CELLS", str(n_measured_cells - 1))
    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition()


@pytest.mark.parametrize(
    "first_line",
    [
        " \t\n",  # -- a whitespace-only line is skipped, so the wide line is the first record --
        '"x\n"',  # -- a quoted newline does not end the first record --
        "\x0c",  # -- form-feed is not a line ending, so the commas are on the first line --
        'a"b',  # -- a quote inside a field does not open a quoted field --
        "\ufeff\n",  # -- a byte-order mark is dropped, leaving a blank line that is skipped --
    ],
)
def test_check_cell_count_measures_the_record_pandas_sizes_the_data_frame_by(
    first_line: str, monkeypatch: pytest.MonkeyPatch
):
    # -- Pandas reads 4 rows x 101 columns from each of these --
    file = io.BytesIO((first_line + "," * 100 + "\n" + "a,b\n" * 3).encode())
    monkeypatch.setenv("CSV_MAX_CELLS", "403")

    with pytest.raises(UnprocessableEntityError, match="101 columns"):
        check_cell_count(file, ",", None)


def test_partition_csv_is_not_tricked_into_millions_of_rows_by_a_carriage_return():
    # -- Pandas 2.x's C tokenizer reads this as 262,145 rows --
    elements = partition_csv(file=io.BytesIO(b"a,b\n\r ,c\n"))

    assert elements[0].metadata.text_as_html == (
        "<table><tr><td>a</td><td>b</td></tr><tr><td/><td>c</td></tr></table>"
    )


@pytest.mark.parametrize(("python_engine", "expected_width"), [(True, 11), (False, 1)])
def test_first_record_width_applies_each_pandas_engines_blank_line_rule(
    python_engine: bool, expected_width: int
):
    # -- the Python engine skips a record whose one value is whitespace, even quoted; the C engine
    # -- skips only an unquoted line of spaces and tabs --
    chunks = iter(['"  "\n' + ";" * 10 + "\n"])

    width, _ = _first_record_width(chunks, ";", python_engine, 10**9, Mock())

    assert width == expected_width


def test_partition_csv_sniffs_the_delimiter_from_the_first_non_blank_line():
    # -- the context's sniffer only tries ",;|", so Pandas' delimiter is sniffed here --
    elements = partition_csv(file=io.BytesIO(b"\n\na\tb\tc\n1\t2\t3\n"))

    assert elements[0].metadata.text_as_html == (
        "<table><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>1</td><td>2</td><td>3</td></tr>"
        "</table>"
    )


def test_read_delimited_text_streams_the_file_in_chunks(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1)
    read_sizes: list[int] = []

    class RecordingBytesIO(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            read_sizes.append(-1 if size is None else size)
            return super().read(size)

    # -- with 1-byte chunks every "\r" is held back to see whether a "\n" follows it --
    dataframe = read_delimited_text(
        RecordingBytesIO(b'a,"x\r\ny"\r\nc,"d\re"\r'), sep=",", header=None, encoding=None
    )

    assert dataframe.values.tolist() == [["a", "x\r\ny"], ["c", "d\ne"]]
    assert set(read_sizes) == {1}


def test_partition_csv_reads_a_file_with_no_usable_delimiter_as_one_column():
    # -- each quoted record holds one value and has no field separator --
    elements = partition_csv(file=io.BytesIO(b'"a"\n"b"\n'))

    assert (
        elements[0].metadata.text_as_html == "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>"
    )


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize(
    "content",
    [
        # -- the sniffer took the "t" of "Note" for the delimiter, and the second line, with two of
        # -- them, raised a Pandas `ParserError` --
        b"Note\nfirst entry\nwatch the date\nok\n",
        # -- the "e" of "Header", so each value was split around its "e" --
        b"Header\nValue1\nValue2\n",
        # -- a space, when the first line is two words --
        b"Customer name\nAnn Lee\nBo\n",
        b"a b c\n1 2 3\n",
        b"a:b\n1:2\n",
    ],
)
def test_partition_csv_reads_a_single_column_file_as_one_column(
    content: bytes, include_header: bool, tmp_path: Path
):
    lines = content.decode().splitlines()
    path = tmp_path / "column.csv"
    path.write_bytes(content)

    elements = partition_csv(filename=str(path), include_header=include_header)

    assert elements[0].text == "\n\n".join(lines)
    assert elements[0].metadata.text_as_html == (
        "<table>" + "".join(f"<tr><td>{line}</td></tr>" for line in lines) + "</table>"
    )


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize(
    ("first", "expected"),
    [(b'"A|B"', "A|B"), (b'"A""|""B"', 'A"|"B')],
)
def test_partition_csv_counts_and_reads_quoted_punctuation_as_one_cell(
    first: bytes,
    expected: str,
    ending: bytes,
    include_header: bool,
    monkeypatch: pytest.MonkeyPatch,
):
    data = ending.join([first, b"C|D|E", b""])
    monkeypatch.setenv("CSV_MAX_CELLS", "2")

    (table,) = partition_csv(file=io.BytesIO(data), include_header=include_header)

    assert table.text == f"{expected}\n\nC|D|E"
    assert table.metadata.text_as_html == (
        f"<table><tr><td>{expected}</td></tr><tr><td>C|D|E</td></tr></table>"
    )
    monkeypatch.setenv("CSV_MAX_CELLS", "1")
    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(file=io.BytesIO(data), include_header=include_header)


@pytest.mark.parametrize("sep", [",", ";", "|", "\t"])
@pytest.mark.parametrize("include_header", [False, True])
def test_partition_csv_finds_the_delimiter_outside_quoted_cells(sep: str, include_header: bool):
    data = f'\ufeff"A,;|""B"{sep}count\n"C,;|D"{sep}2\n'.encode()

    (table,) = partition_csv(file=io.BytesIO(data), include_header=include_header)

    assert table.text == 'A,;|"B count\n\nC,;|D 2'
    assert table.metadata.text_as_html == (
        '<table><tr><td>A,;|"B</td><td>count</td></tr><tr><td>C,;|D</td><td>2</td></tr></table>'
    )


@pytest.mark.parametrize("sep", [";", "|", "\t"])
@pytest.mark.parametrize("header", ["", "Name{sep}Price\n", "Name{sep}Price (EUR, net)\n"])
@pytest.mark.parametrize("number", ["1,5", "-1.234,56", "$1,234", "1,50 €", "1 234,50"])
def test_partition_csv_keeps_a_number_with_a_comma_in_one_cell(sep: str, header: str, number: str):
    # -- the comma of the numbers is on every row, as regular as the delimiter --
    data = header.format(sep=sep) + f"A{sep}{number}\n" * 30 + f"B{sep}2\nC{sep}\n"

    (table,) = partition_csv(file=io.BytesIO(data.encode()))

    assert table.metadata.text_as_html == (
        "<table>"
        + "".join(
            f"<tr><td>{name}</td>{f'<td>{price}</td>' if price else '<td/>'}</tr>"
            for name, price in (line.split(sep) for line in data.splitlines())
        )
        + "</table>"
    )


@pytest.mark.parametrize(
    "content",
    [
        # -- the header has no ";", so the ones on the rows are part of a cell --
        "id,pair\n" + "1,2;3\n" * 30,
        # -- the pieces between the ";" are not a column of numbers --
        "1,x;y\n2,z;w\n",
        "1,2,x;y\n3,4,z;w\n",
        "x;1,2\ny;z,3\n4;5,6\n",
    ],
)
def test_partition_csv_keeps_other_punctuation_in_a_cell_of_a_comma_delimited_file(content: str):
    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    assert table.metadata.text_as_html == (
        "<table>"
        + "".join(
            "<tr>" + "".join(f"<td>{cell}</td>" for cell in line.split(",")) + "</tr>"
            for line in content.splitlines()
        )
        + "</table>"
    )


@pytest.mark.parametrize(
    ("content", "rows"),
    [
        # -- a delimiter at the end of every line leaves nothing beside the numbers --
        (
            "10,20,30;\n40,50,60;\n70,80,90;\n",
            [["10", "20", "30;"], ["40", "50", "60;"], ["70", "80", "90;"]],
        ),
        ("a,b,c;\n1,2,3;\n4,5,6;\n", [["a", "b", "c;"], ["1", "2", "3;"], ["4", "5", "6;"]]),
        ("1,2,3\t\n4,5,6\t\n", [["1", "2", "3"], ["4", "5", "6"]]),
        ("1,5;\n2,5;\n", [["1", "5;"], ["2", "5;"]]),
        # -- a list of numbers is not a number, and neither is a number with a comma at its end --
        ("1,2,3;x\n4,5,6;y\n", [["1", "2", "3;x"], ["4", "5", "6;y"]]),
        ("id,\tname\n1,\tfoo\n2,\tbar\n", [["id", "name"], ["1", "foo"], ["2", "bar"]]),
        # -- the commas on the other side of the ";" or "|" separate fields --
        ("3,10;20,red\n4,15;30,blue\n", [["3", "10;20", "red"], ["4", "15;30", "blue"]]),
        (
            "1001,5|7,Alice,NY\n1002,3|9,Bob,LA\n",
            [["1001", "5|7", "Alice", "NY"], ["1002", "3|9", "Bob", "LA"]],
        ),
        ("3,10;20,7,8\n4,15;30,9,1\n", [["3", "10;20", "7", "8"], ["4", "15;30", "9", "1"]]),
        ("3,10;20,7,8 \n4,15;30,9,1 \n", [["3", "10;20", "7", "8"], ["4", "15;30", "9", "1"]]),
        ("3,10;20, \n4,15;30, \n", [["3", "10;20", ""], ["4", "15;30", ""]]),
        (
            "3,10;20,2026-01-02\n4,15;30,2.5\n",
            [["3", "10;20", "2026-01-02"], ["4", "15;30", "2.5"]],
        ),
        ('3,10;20,\n4,15;30,"a, b"\n', [["3", "10;20", ""], ["4", "15;30", "a, b"]]),
        ("red,1;2,50\nblue,3;4,60\n", [["red", "1;2", "50"], ["blue", "3;4", "60"]]),
        # -- one line does not show which of the two is the delimiter --
        ("1,5;2\n3,4\n5\n", [["1", "5;2"], ["3", "4"], ["5", ""]]),
        ("1,5;2\n", [["1", "5;2"]]),
    ],
)
def test_partition_csv_keeps_the_comma_of_a_comma_delimited_file(
    content: str, rows: list[list[str]]
):
    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    assert table.metadata.text_as_html == (
        "<table>"
        + "".join(
            "<tr>" + "".join(f"<td>{cell}</td>" if cell else "<td/>" for cell in row) + "</tr>"
            for row in rows
        )
        + "</table>"
    )


@pytest.mark.parametrize("text", ["Doe, Jane", "Brett 2,5x3,5", "2,5 kg", "sizes 1, 2, 3"])
@pytest.mark.parametrize("sep", [";", "|", "\t"])
def test_partition_csv_keeps_text_with_a_comma_beside_a_number_with_a_comma(text: str, sep: str):
    data = f"A{sep}{text}{sep}1,50\nB{sep}{text}{sep}8,90\n"

    (table,) = partition_csv(file=io.BytesIO(data.encode()))

    assert table.metadata.text_as_html == (
        f"<table><tr><td>A</td><td>{text}</td><td>1,50</td></tr>"
        f"<tr><td>B</td><td>{text}</td><td>8,90</td></tr></table>"
    )


def test_delimiter_beside_numbers_does_not_split_a_sample_with_a_very_long_line():
    # -- a sample is about 64 KB, but its first line is kept whole however long it is --
    line = ";".join(["1,5"] * 100)
    long_line = ";".join(["1,5"] * 100_000)

    assert csv_module._delimiter_beside_numbers(f"{line}\n{line}\n") == ";"
    assert csv_module._delimiter_beside_numbers(f"{long_line}\n{long_line}\n") is None


def test_partition_csv_preserves_a_literal_quote_after_punctuation_in_an_unquoted_cell():
    (table,) = partition_csv(file=io.BytesIO(b'first,second\nsay;"hi,2\n'))

    assert table.text == 'first second\n\nsay;"hi 2'
    assert table.metadata.text_as_html == (
        '<table><tr><td>first</td><td>second</td></tr><tr><td>say;"hi</td><td>2</td></tr></table>'
    )


@pytest.mark.parametrize("include_header", [False, True])
def test_partition_csv_reads_a_field_a_row_does_not_have_as_an_empty_cell(include_header):
    # -- a row that stops short of the last column. The whole-file sniffer fails on ragged rows, so
    # -- Pandas reads this file with its Python engine, which hands that field back as `None`; a
    # -- `None` cell is written as the literal word "None" by `DataFrame.to_html()` before `na_rep`
    # -- is consulted, so it must not reach the element text or the table HTML --
    elements = partition_csv(file=io.BytesIO(b"a,b,c\n1,2,3\n4,5\n"), include_header=include_header)

    assert elements[0].text == "a b c\n\n1 2 3\n\n4 5"
    assert elements[0].metadata.text_as_html == (
        "<table><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>1</td><td>2</td><td>3</td></tr>"
        "<tr><td>4</td><td>5</td><td/></tr></table>"
    )


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize(
    ("content", "expected_text"),
    [
        # -- a row missing two fields adds no "None" for either of them --
        pytest.param(b"a,b,c\n1,2,3\n4\n", "a b c\n\n1 2 3\n\n4", id="missing-two-fields"),
        # -- cells that really say None or nan stay as written --
        pytest.param(
            b"a,b,c\nNone,nan,3\n4,5\n", "a b c\n\nNone nan 3\n\n4 5", id="literal-none-and-nan"
        ),
    ],
)
def test_partition_csv_missing_fields_do_not_swallow_written_values(
    content: bytes, expected_text: str, include_header: bool
):
    elements = partition_csv(file=io.BytesIO(content), include_header=include_header)

    assert elements[0].text == expected_text


# ================================================================================================
# UNIT-TESTS
# ================================================================================================


class Describe_CsvPartitioningContext:
    """Unit-test suite for `unstructured.partition.csv._CsvPartitioningContext`."""

    # -- .load() ------------------------------------------------

    def it_provides_a_validating_alternate_constructor(self):
        ctx = _CsvPartitioningContext.load(
            file_path=example_doc_path("stanley-cups.csv"),
            file=None,
            include_header=True,
        )
        assert isinstance(ctx, _CsvPartitioningContext)

    def and_the_validating_constructor_raises_on_an_invalid_context(self):
        with pytest.raises(ValueError, match="either file-path or file-like object must be prov"):
            _CsvPartitioningContext.load(
                file_path=None,
                file=None,
                include_header=True,
            )

    # -- .sniff_delimiter() --------------------------------------

    @pytest.mark.parametrize(
        "file_name",
        [
            "stanley-cups.csv",
            # -- Issue #2643: previously raised `_csv.Error: Could not determine delimiter` on
            # -- this file
            "csv-with-long-lines.csv",
        ],
    )
    def it_auto_detects_the_delimiter_for_a_comma_delimited_CSV_file(self, file_name: str):
        ctx = _CsvPartitioningContext(example_doc_path(file_name))
        assert ctx.sniff_delimiter("utf-8") == ","

    def and_it_auto_detects_the_delimiter_for_a_semicolon_delimited_CSV_file(self):
        ctx = _CsvPartitioningContext(example_doc_path("semicolon-delimited.csv"))
        assert ctx.sniff_delimiter("utf-8") == ";"

    def but_it_returns_None_as_the_delimiter_for_a_single_column_CSV_file(self):
        ctx = _CsvPartitioningContext(example_doc_path("single-column.csv"))
        assert ctx.sniff_delimiter("utf-8") is None

    # -- .header ------------------------------------------------

    @pytest.mark.parametrize(("include_header", "expected_value"), [(False, None), (True, 0)])
    def it_identifies_the_header_row_based_on_include_header_arg(
        self, include_header: bool, expected_value: int | None
    ):
        assert _CsvPartitioningContext(include_header=include_header).header == expected_value

    # -- .last_modified -----------------------------------------

    def it_gets_last_modified_from_the_filesystem_when_a_path_is_provided(
        self, get_last_modified_date_: Mock
    ):
        filesystem_last_modified = "2024-08-04T02:23:53"
        get_last_modified_date_.return_value = filesystem_last_modified
        ctx = _CsvPartitioningContext(file_path="a/b/document.csv")

        last_modified = ctx.last_modified

        get_last_modified_date_.assert_called_once_with("a/b/document.csv")
        assert last_modified == filesystem_last_modified

    def and_it_falls_back_to_None_for_the_last_modified_date_when_file_path_is_not_provided(self):
        file = io.BytesIO(b"abcdefg")
        ctx = _CsvPartitioningContext(file=file)

        last_modified = ctx.last_modified

        assert last_modified is None

    # -- .open() ------------------------------------------------

    def it_provides_transparent_access_to_the_source_file_when_it_is_a_file_like_object(self):
        with open(example_doc_path("stanley-cups.csv"), "rb") as f:
            # -- read so file cursor is at end of file --
            f.read()
            ctx = _CsvPartitioningContext(file=f)
            with ctx.open() as file:
                assert file is f
                # -- read cursor is reset to 0 on .open() context entry --
                assert f.tell() == 0
                assert file.read(14) == b"Stanley Cups,,"
                assert f.tell() == 14

            # -- and read cursor is reset to 0 on .open() context exit --
            assert f.tell() == 0

    def it_provides_transparent_access_to_the_source_file_when_it_is_a_file_path(self):
        ctx = _CsvPartitioningContext(example_doc_path("stanley-cups.csv"))
        with ctx.open() as file:
            assert file.read(14) == b"Stanley Cups,,"

    # -- .validate() --------------------------------------------

    def it_raises_when_neither_file_path_nor_file_is_provided(self):
        with pytest.raises(ValueError, match="either file-path or file-like object must be prov"):
            _CsvPartitioningContext()._validate()

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest) -> Mock:
        return function_mock(request, "unstructured.partition.csv.get_last_modified_date")


# -- streaming and boundaries --------------------------------------------------------------------


def test_partition_csv_reads_past_a_long_blank_prefix_in_linear_time(
    monkeypatch: pytest.MonkeyPatch,
):
    # -- no delimiter in the context's sample, so the delimiter is sniffed past the blank lines and
    # -- every blank line is replayed to Pandas' Python engine --
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1024)
    data = b"\n" * 200_000 + b"a\tb\n1\t2\n"

    elements = partition_csv(file=io.BytesIO(data))

    assert elements[0].metadata.text_as_html == (
        "<table><tr><td>a</td><td>b</td></tr><tr><td>1</td><td>2</td></tr></table>"
    )


def test_lone_carriage_return_reader_copies_each_character_a_bounded_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1024)
    data = b"\n" * 200_000 + b"a\tb\n1\t2\n"
    reader = csv_module._LoneCarriageReturnReader(io.BytesIO(data), None)

    assert reader.peek_first_non_blank_line() == "a\tb\n"
    lines = list(iter(reader.readline, ""))

    assert len(lines) == 200_002
    assert "".join(lines) == data.decode()
    assert reader._chars_copied <= 3 * len(data)


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("first", "expected"), [("x\ty", "x y more"), ("Customer", "Customer more")]
)
def test_partition_csv_sniffs_the_separator_after_a_multiline_first_cell(
    include_header: bool, ending: str, first: str, expected: str, monkeypatch: pytest.MonkeyPatch
):
    data = ending.join([f'"{first}', 'more"\tAmount', "Ann\t5", ""]).encode()
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 3)
    monkeypatch.setenv("CSV_MAX_CELLS", "4")

    (table,) = partition_csv(file=io.BytesIO(data), include_header=include_header)

    assert table.text == f"{expected} Amount\n\nAnn 5"
    assert table.metadata.text_as_html == (
        f"<table><tr><td>{expected}</td><td>Amount</td></tr><tr><td>Ann</td><td>5</td></tr></table>"
    )
    monkeypatch.setenv("CSV_MAX_CELLS", "3")
    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(file=io.BytesIO(data), include_header=include_header)


def test_multiline_sniff_bounds_lookahead_and_replays_the_chunks(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1024)
    data = b'\n"first\n' + b"x" * 200_000 + b'"\tend\n'
    file = io.BytesIO(data)
    reader = csv_module._LoneCarriageReturnReader(file, None)

    assert reader.sniff_delimiter() == csv_module._ONE_COLUMN_DELIMITER
    assert file.tell() <= 65_536 + 1024
    buffered = list(reader._chunks)
    replay = reader.iter_chunks()
    assert all(next(replay) is chunk for chunk in buffered)
    assert "".join(itertools.chain(buffered, replay)) == data.decode()


def test_partition_csv_counts_the_implicit_index_column_of_a_header(
    monkeypatch: pytest.MonkeyPatch,
):
    # -- data rows one field wider than the header make the table 3 columns wide --
    data = b"a,b\n1,2,3\n4,5,6\n"
    monkeypatch.setenv("CSV_MAX_CELLS", str(3 * 3))
    assert len(partition_csv(file=io.BytesIO(data), include_header=True)) == 1

    monkeypatch.setenv("CSV_MAX_CELLS", str(3 * 3 - 1))
    with pytest.raises(UnprocessableEntityError, match="3 columns"):
        partition_csv(file=io.BytesIO(data), include_header=True)


@pytest.mark.parametrize(
    "data",
    [
        '﻿é,ü\r\nx,"a\r\nb"\r\n',  # -- BOM, multibyte, CRLF inside and outside quotes --
        '日本,語\r1,"2\r3"\r\r\n',  # -- lone "\r" inside and outside quotes --
        '﻿﻿\n"q""uote","é"\n',  # -- repeated BOM, doubled quote --
    ],
)
@pytest.mark.parametrize("chunk_size", [1, 3])
def test_reading_does_not_depend_on_where_chunks_split_the_file(
    data: str, chunk_size: int, monkeypatch: pytest.MonkeyPatch
):
    encoded = data.encode()
    expected_text = csv_module._LoneCarriageReturnReader(io.BytesIO(encoded), None).read()
    expected_frame = read_delimited_text(io.BytesIO(encoded), sep=",", header=None, encoding=None)
    expected_cells = expected_frame.shape[0] * expected_frame.shape[1]

    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", chunk_size)

    assert csv_module._LoneCarriageReturnReader(io.BytesIO(encoded), None).read() == expected_text
    frame = read_delimited_text(io.BytesIO(encoded), sep=",", header=None, encoding=None)
    assert frame.equals(expected_frame)
    monkeypatch.setenv("CSV_MAX_CELLS", str(expected_cells - 1))
    with pytest.raises(UnprocessableEntityError):
        check_cell_count(io.BytesIO(encoded), ",", None)


@pytest.mark.parametrize(
    "data",
    [
        b"h"
        + b"," * 100
        + b"\n"
        + b"a\n" * 100_000,  # -- the first record alone passes the limit --
        b"a,b\n" * 100_000,  # -- the rows pass the limit --
    ],
)
def test_check_cell_count_stops_reading_once_the_limit_is_passed(
    data: bytes, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 64)
    monkeypatch.setenv("CSV_MAX_CELLS", "50")
    n_bytes_read = 0

    class CountingBytesIO(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal n_bytes_read
            chunk = super().read(size)
            n_bytes_read += len(chunk)
            return chunk

    with pytest.raises(UnprocessableEntityError):
        check_cell_count(CountingBytesIO(data), ",", None)

    assert n_bytes_read <= 4 * 64


def test_peek_first_non_blank_line_completes_a_line_across_a_chunk_of_only_a_held_carriage_return(
    monkeypatch: pytest.MonkeyPatch,
):
    # -- with 1-byte chunks the "\r" chunk queues nothing until the "\n" after it arrives --
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1)
    reader = csv_module._LoneCarriageReturnReader(io.BytesIO(b"a\r\nb\n"), None)

    assert reader.peek_first_non_blank_line() == "a\r\n"
    assert reader.read() == "a\r\nb\n"


def test_partition_csv_counts_index_names_the_python_engine_infers(
    mocker: MockFixture, monkeypatch: pytest.MonkeyPatch
):
    # -- the context's sniffer only tries ",;|", so this tab-delimited file is read by Pandas'
    # -- Python engine. Its second data row is as wide as the first plus the header, so Pandas
    # -- makes the first data row the index names: 3 columns, from a 2-field header --
    data = b"a\tb\nidx\ni\t1\t2\n" + b"j\t3\t4\n" * 10
    pandas_cells = 13 * 3
    monkeypatch.setenv("CSV_MAX_CELLS", str(pandas_cells - 1))
    read_csv_ = mocker.patch.object(pd, "read_csv")

    with pytest.raises(UnprocessableEntityError, match="3 columns"):
        partition_csv(file=io.BytesIO(data), include_header=True)

    read_csv_.assert_not_called()


@pytest.mark.parametrize("include_header", [True, False])
def test_partition_csv_reads_each_cell_as_written(tmp_path: Path, include_header: bool):
    file_path = tmp_path / "cells.csv"
    file_path.write_text("name,qty,status,code\nPen,12,N/A,007\nInk,,NULL,010\nPad,7,None,\n")

    element = partition_csv(str(file_path), include_header=include_header)[0]

    assert element.text == "name qty status code\n\nPen 12 N/A 007\n\nInk NULL 010\n\nPad 7 None"


def test_partition_csv_reads_a_line_break_in_a_quoted_cell_as_whitespace_not_an_escape():
    data = b'name,address\r\nAlice,"1 Main St\r\nSpringfield"\r\nBob,"x<y\t& z"\r\n'

    element = partition_csv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "name address\n\nAlice 1 Main St Springfield\n\nBob x<y & z"
    assert element.metadata.text_as_html == (
        "<table><tr><td>name</td><td>address</td></tr>"
        "<tr><td>Alice</td><td>1 Main St Springfield</td></tr>"
        "<tr><td>Bob</td><td>x&lt;y &amp; z</td></tr></table>"
    )


def test_partition_csv_decompresses_a_compressed_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    file_path = tmp_path / "table.csv.gz"
    with gzip.open(file_path, "wb") as f:
        f.write(b"a,b\n1,2\n")

    (table,) = partition_csv(str(file_path))

    assert table.text == "a b\n\n1 2"

    # -- the size check measures the decompressed content --
    monkeypatch.setenv("CSV_MAX_CELLS", "3")
    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(str(file_path))


@pytest.mark.parametrize(
    ("suffix", "open_compressed"),
    [(".gz", gzip.open), (".bz2", bz2.open), (".xz", lzma.open)],
)
def test_partition_csv_decompresses_a_filename_named_for_its_compression(
    tmp_path: Path, suffix: str, open_compressed
):
    file_path = tmp_path / f"table.csv{suffix}"
    with open_compressed(file_path, "wb") as f:
        f.write(b"a,b\n1,2\n")

    assert partition_csv(str(file_path))[0].text == "a b\n\n1 2"


def test_partition_csv_produces_no_elements_for_an_empty_compressed_file(tmp_path: Path):
    file_path = tmp_path / "table.csv.gz"
    with gzip.open(file_path, "wb"):
        pass

    assert partition_csv(str(file_path)) == []


def test_partition_csv_decompresses_a_zstandard_filename(tmp_path: Path):
    zstandard = pytest.importorskip("zstandard")

    file_path = tmp_path / "table.csv.zst"
    with zstandard.open(file_path, "wb") as f:
        f.write(b"a,b\n1,2\n")

    (table,) = partition_csv(str(file_path))

    assert table.text == "a b\n\n1 2"


def test_partition_csv_produces_no_elements_for_an_empty_zstandard_file(tmp_path: Path):
    zstandard = pytest.importorskip("zstandard")

    file_path = tmp_path / "table.csv.zst"
    with zstandard.open(file_path, "wb"):
        pass

    assert partition_csv(str(file_path)) == []


@pytest.mark.parametrize("suffix", [".zip", ".tar", ".tar.gz", ".tar.xz"])
def test_partition_csv_reads_a_single_file_archive_or_compressed_file_by_its_name(
    tmp_path: Path, suffix: str
):
    # -- the file is opened before Pandas sees it, so its name alone says how to decompress it --
    data = b"a,b\n1,2\n"
    file_path = tmp_path / f"table.csv{suffix}"
    if suffix == ".zip":
        with zipfile.ZipFile(file_path, "w") as archive:
            archive.writestr("table.csv", data)
    elif suffix.startswith(".tar"):
        with tarfile.open(file_path, "w" + suffix[4:].replace(".", ":")) as archive:
            member = tarfile.TarInfo("table.csv")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    else:
        file_path.write_bytes({".bz2": bz2.compress, ".xz": lzma.compress}[suffix](data))

    (table,) = partition_csv(str(file_path))

    assert table.text == "a b\n\n1 2"


class _UnsupportedLineReads:
    """A binary reader with chunk reads only, like a zstd decompression stream."""

    def __init__(self, data: bytes):
        self._data = io.BytesIO(data)

    def readlines(self, limit: int) -> list[bytes]:
        raise io.UnsupportedOperation

    def read(self, size: int = -1) -> bytes:
        return self._data.read(size)


@pytest.mark.parametrize(
    ("data", "limit"),
    [
        (b"a,b\n1,2\n3,4\n", 65536),  # -- an ordinary sample within a single chunk --
        (b"\na,b\n", 65536),  # -- an empty first line: a line break at offset zero --
        (b"a" * 300_000 + b"\n1,2\n", 65536),  # -- a wide first row spans several chunks --
        (b"a,b\r1,2\r3,4\r", 65536),  # -- lone carriage returns: one whole line at EOF --
        (b"", 65536),  # -- an empty stream --
        (b"a,b\n", 65536),  # -- a terminator exactly at the end: no trailing fragment --
        (b"ab\n", 2),  # -- a sample that stops only past the limit, not at it --
        (b"ab\ncd\n", 4),  # -- a sample that keeps the line that passes the limit --
    ],
)
def test_read_whole_lines_chunk_fallback_matches_readlines(data: bytes, limit: int):
    expect = io.BytesIO(data).readlines(limit)

    assert _read_whole_lines(_UnsupportedLineReads(data), limit) == expect


def test_read_whole_lines_chunk_fallback_reassembles_lines_across_chunk_reads(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 7)

    data = b"a,b\r1,2\r,3\n4,5\n"
    expect = io.BytesIO(data).readlines(65536)

    assert _read_whole_lines(_UnsupportedLineReads(data), 65536) == expect


def test_read_whole_lines_chunk_fallback_stops_only_past_the_limit():
    # -- the sample keeps every whole line up to and past the limit, so an exact
    # -- boundary keeps one more line than io.BytesIO.readlines(3) --
    assert _read_whole_lines(_UnsupportedLineReads(b"ab\ncd\n"), 3) == [b"ab\n", b"cd\n"]


def test_partition_csv_reads_a_repeated_header_label_as_written(tmp_path: Path):
    file_path = tmp_path / "repeated-labels.csv"
    file_path.write_text("name,name,age\nAlice,Bob,30\n")

    element = partition_csv(str(file_path), include_header=True)[0]

    assert element.text == "name name age\n\nAlice Bob 30"
    assert element.metadata.text_as_html == (
        "<table><tr><td>name</td><td>name</td><td>age</td></tr>"
        "<tr><td>Alice</td><td>Bob</td><td>30</td></tr></table>"
    )


def test_partition_csv_keeps_a_genuinely_suffixed_label_when_labels_repeat(tmp_path: Path):
    file_path = tmp_path / "genuine-suffix.csv"
    file_path.write_text("name,name,name.1\nAlice,Bob,Cara\n")

    element = partition_csv(str(file_path), include_header=True)[0]

    assert element.text == "name name name.1\n\nAlice Bob Cara"


def test_partition_csv_restores_a_repeated_label_without_touching_unnamed_cells(
    tmp_path: Path,
):
    file_path = tmp_path / "repeated-with-blank.csv"
    file_path.write_text("name,,name\nAlice,Bob,Cara\n")

    element = partition_csv(str(file_path), include_header=True)[0]

    assert element.text == "name Unnamed: 1 name\n\nAlice Bob Cara"


def test_partition_csv_reads_a_quoted_repeated_header_label_as_written():
    element = partition_csv(file=io.BytesIO(b'"name","name"\nAlice,Bob\n'), include_header=True)[0]

    assert element.text == "name name\n\nAlice Bob"


def test_partition_csv_reads_a_repeated_header_label_with_crlf_endings_as_written():
    data = b"name,name\r\nAlice,Bob\r\n"

    element = partition_csv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "name name\n\nAlice Bob"


def test_partition_csv_leaves_the_labels_alone_when_a_quoted_header_cell_spans_lines():
    # -- the first line alone is not the whole header record, so its fields cannot be compared
    # -- with the columns and the labels are left as read --
    data = b'"a\nb",a\nv1,v2\n'

    element = partition_csv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "a b a\n\nv1 v2"


def test_partition_csv_keeps_an_empty_header_record_off_the_data_rows(tmp_path: Path):
    # -- the sniff reads a line of only tabs as blank, but the read keeps it as the header
    # -- record of empty cells, so its "Unnamed" labels are not replaced by data-row values --
    file_path = tmp_path / "empty-header.csv"
    file_path.write_text("\t\nA\tA\n")

    element = partition_csv(str(file_path), include_header=True)[0]

    assert element.text == "Unnamed: 0 Unnamed: 1\n\nA A"


def test_the_header_record_splitter_agrees_with_the_csv_module():
    # -- the header record is split for restoration by an in-module scanner, so the labels do
    # -- not depend on the csv module's process-wide field-size limit; over every record that
    # -- scanner can be reached with (whole within one line, so no field spans lines) it splits
    # -- a record exactly as the csv module would --
    for sep in ("\t", ","):
        no_record: list[str] = []
        alphabet = ("a", sep, '"', " ")
        for length in range(8):
            for chars in itertools.product(alphabet, repeat=length):
                for suffix in ("", "\n", "\r\n"):
                    line = "".join(chars) + suffix
                    if not csv_module._record_is_complete(line, sep):
                        continue
                    assert csv_module._split_header_record(line, sep) == next(
                        csv.reader([line], delimiter=sep), no_record
                    )


def test_a_bounded_header_peek_reads_no_more_than_its_chunk_budget(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 1024)
    data = b"\n" * 40_000 + b"name\tname\nA\tB\n"
    reader = csv_module._LoneCarriageReturnReader(io.BytesIO(data), None)

    # -- the budget is given up on, not read past, and no more than it stays queued --
    assert csv_module._peek_header_line(reader, "\t") == ""
    n_queued_chars = sum(len(chunk) for chunk in reader._chunks)
    assert n_queued_chars <= (csv_module._HEADER_PEEK_MAX_CHUNKS + 1) * 1024

    # -- an unbounded peek still finds the line, and the chunks stay queued for the read --
    assert reader.peek_first_non_blank_line() == "name\tname\n"


@pytest.mark.parametrize(("prefix", "field_length"), [("", 80), ("\n" * 80, 1), ("\n" * 80, 80)])
@pytest.mark.parametrize("suffix", ["", "\n"])
def test_a_bounded_header_peek_counts_prefilled_text(
    monkeypatch: pytest.MonkeyPatch, prefix: str, suffix: str, field_length: int
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 32)
    monkeypatch.setattr(csv_module, "_HEADER_PEEK_MAX_CHUNKS", 2)
    text = prefix + "name\tname\t" + "\u00e9" * field_length + suffix
    reader = csv_module._LoneCarriageReturnReader(io.BytesIO(text.encode()), None)
    assert reader.peek_first_non_blank_line() == text[len(prefix) :]
    queued = tuple(reader._chunks)
    copied = reader._chars_copied

    assert csv_module._peek_header_line(reader, "\t") == ""
    assert reader._chars_copied - copied <= 64
    assert tuple(reader._chunks) == queued
    assert reader.read() == text


@pytest.mark.parametrize("prefill", [False, True])
@pytest.mark.parametrize("length", [63, 64, 65])
def test_a_bounded_header_peek_applies_the_same_text_boundary_to_prefilled_input(
    monkeypatch: pytest.MonkeyPatch, prefill: bool, length: int
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 32)
    monkeypatch.setattr(csv_module, "_HEADER_PEEK_MAX_CHUNKS", 2)
    text = "name\tname\t" + "x" * (length - len("name\tname\t") - 1) + "\n"
    reader = csv_module._LoneCarriageReturnReader(io.BytesIO(text.encode()), None)
    if prefill:
        assert reader.peek_first_non_blank_line() == text

    assert csv_module._peek_header_line(reader, "\t") == (text if length <= 64 else "")
    assert reader.read() == text


@pytest.mark.parametrize("duplicate", [False, True])
def test_partition_csv_does_not_split_an_oversized_sniffed_header(
    monkeypatch: pytest.MonkeyPatch, mocker: MockFixture, duplicate: bool
):
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 32)
    monkeypatch.setattr(csv_module, "_HEADER_PEEK_MAX_CHUNKS", 2)
    second_label = "name" if duplicate else "other"
    long_label = "\u00e9" * 80
    text = f"name\t{second_label}\t{long_label}\nA\tB\tC\n"
    sniff = mocker.spy(csv_module, "_sniff_delimiter")
    split = mocker.spy(csv_module, "_split_header_record")

    element = partition_csv(file=io.BytesIO(text.encode()), include_header=True)[0]

    assert sniff.call_count == 2
    assert all(call.args[0].startswith("name\t") for call in sniff.call_args_list)
    split.assert_not_called()
    expected_second = "name.1" if duplicate else "other"
    assert element.text == f"name {expected_second} {long_label}\n\nA B C"
    assert f"<td>{expected_second}</td>" in element.metadata.text_as_html


def test_partition_csv_headerless_sniffed_read_does_not_hold_the_first_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # -- the context's sniffer only tries ",;|", so a tab-delimited file is sniffed again by the
    # -- read itself, without a header: the sample that sniff joins is a whole data record of any
    # -- size, so it must stay a temporary and no local of read_delimited_text() may still hold
    # -- it while pd.read_csv() builds the data-frame --
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 32)
    first_record = "x" * 4096 + "\ty\tz\n"
    read_csv_ = pd.read_csv
    held_during_the_read: list[str] = []
    read_kwargs: dict[str, object] = {}

    def read_csv_keeping_only_the_parse(*args, **kwargs):
        caller_locals = sys._getframe(1).f_locals
        held_during_the_read[:] = [
            value for value in caller_locals.values() if isinstance(value, str) and len(value) > 64
        ]
        read_kwargs.update(kwargs)
        return read_csv_(*args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", read_csv_keeping_only_the_parse)

    element = partition_csv(file=io.BytesIO((first_record + "a\tb\tc\n").encode()))[0]

    assert read_kwargs.get("sep") == "\t"
    assert read_kwargs.get("engine") == "python"
    assert held_during_the_read == []
    assert element.text == "x" * 4096 + " y z\n\na b c"


@pytest.mark.parametrize(
    "filename",
    [
        "http://127.0.0.1:1/documents/stanley-cups.csv",
        "https://example.com/documents/stanley-cups.csv.gz",
        "s3://unstructured-test/csv/stanley-cups.csv",
        "file:///nonexistent/stanley-cups.csv",
    ],
)
def test_partition_csv_looks_up_a_URL_filename_locally_and_never_fetches_it(
    monkeypatch: pytest.MonkeyPatch, mocker: MockFixture, filename: str
) -> None:
    # -- Pandas fetches a URL it is given as a string; it is never given one --
    get_handle_ = mocker.spy(csv_module, "get_handle")

    # -- and an HTTP or S3 fetch would resolve its host first --
    def no_network(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("partition_csv() reached for the network")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    with pytest.raises(FileNotFoundError, match=r"HTTP\(S\) address as `url` to `partition\(\)`"):
        partition_csv(filename)
    get_handle_.assert_not_called()


def test_partition_csv_preserves_permission_errors_for_URL_shaped_paths(mocker: MockFixture):
    filename = "https://host/table.csv"
    error = PermissionError("access denied")
    mocker.patch.object(csv_module, "open", side_effect=error, create=True)

    with pytest.raises(PermissionError) as exc:
        partition_csv(filename)

    assert exc.value is error


@pytest.mark.skipif(sys.platform == "win32", reason="':' is not allowed in a Windows file name")
def test_partition_csv_reads_a_local_file_whose_name_looks_like_a_URL(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockFixture
) -> None:
    file_path = tmp_path / "https:" / "example.com" / "table.csv.gz"
    file_path.parent.mkdir(parents=True)
    with gzip.open(file_path, "wb") as f:
        f.write(b"a,b\n1,2\n")
    monkeypatch.chdir(tmp_path)
    get_handle_ = mocker.spy(csv_module, "get_handle")

    (table,) = partition_csv("https://example.com/table.csv.gz")

    assert table.text == "a b\n\n1 2"
    assert table.metadata.filename == "table.csv.gz"
    # -- Pandas gets the opened file, never the name --
    assert get_handle_.call_count >= 2
    assert all(isinstance(c.args[0], io.BufferedReader) for c in get_handle_.call_args_list)


def test_partition_csv_rejects_both_a_filename_and_a_file() -> None:
    with open(example_doc_path("stanley-cups.csv"), "rb") as f:
        with pytest.raises(ValueError, match="Exactly one of filename and file must be specified"):
            partition_csv(example_doc_path("stanley-cups.csv"), file=f)


# -- records wider than the first ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "include_header", "expected_text", "expected_html"),
    [
        # -- a trailing delimiter on one data row, as many exporters write --
        (
            b"name,qty\napple,3,\npear,5\n",
            False,
            "name qty\n\napple 3\n\npear 5",
            "<table><tr><td>name</td><td>qty</td><td/></tr>"
            "<tr><td>apple</td><td>3</td><td/></tr>"
            "<tr><td>pear</td><td>5</td><td/></tr></table>",
        ),
        # -- a closing notes row two fields wider than the rows above it --
        (
            b"name,qty\napple,3\nTotal,3,see note,checked\n",
            False,
            "name qty\n\napple 3\n\nTotal 3 see note checked",
            "<table><tr><td>name</td><td>qty</td><td/><td/></tr>"
            "<tr><td>apple</td><td>3</td><td/><td/></tr>"
            "<tr><td>Total</td><td>3</td><td>see note</td><td>checked</td></tr></table>",
        ),
        # -- with a header, the first field of each data row is kept, not made the row index; the
        # -- header has no cell over the extra column, which is labeled like an empty header cell --
        (
            b"a,b\n1,2,3\n4,5,6\n",
            True,
            "a b Unnamed: 2\n\n1 2 3\n\n4 5 6",
            "<table><tr><td>a</td><td>b</td><td>Unnamed: 2</td></tr>"
            "<tr><td>1</td><td>2</td><td>3</td></tr>"
            "<tr><td>4</td><td>5</td><td>6</td></tr></table>",
        ),
        # -- a repeated header label is read as written, as it is when no row is wider --
        (
            b"name,name\n1,2,3\n",
            True,
            "name name Unnamed: 2\n\n1 2 3",
            "<table><tr><td>name</td><td>name</td><td>Unnamed: 2</td></tr>"
            "<tr><td>1</td><td>2</td><td>3</td></tr></table>",
        ),
    ],
)
def test_partition_csv_keeps_every_field_of_a_record_wider_than_the_first(
    data: bytes, include_header: bool, expected_text: str, expected_html: str
):
    element = partition_csv(file=io.BytesIO(data), include_header=include_header)[0]

    assert element.text == expected_text
    assert element.metadata.text_as_html == expected_html


@pytest.mark.parametrize(
    ("data", "expected_text"),
    [
        (b'"a\nb",a,a\n1,2,3\n', "a b a a.1\n\n1 2 3"),
        (b'"a\nb",a,a\n1,2,3,4\n', "a b a a.1 Unnamed: 3\n\n1 2 3 4"),
    ],
)
def test_partition_csv_labels_a_header_over_two_lines_alike_whatever_the_row_widths(
    data: bytes, expected_text: str
):
    # -- the first line alone is not the whole header record, so the repeated label keeps the
    # -- ".1" Pandas gives it, with or without a data row wider than the header --
    element = partition_csv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == expected_text


def test_partition_csv_keeps_the_data_row_the_python_engine_made_index_names():
    # -- tab-delimited, so read by Pandas' Python engine; the second data row is as wide as the
    # -- first plus the header, which made the first data row the index names --
    data = b"a\tb\nidx\ni\t1\t2\nj\t3\t4\n"

    element = partition_csv(file=io.BytesIO(data), include_header=True)[0]

    assert element.text == "a b Unnamed: 2\n\nidx\n\ni 1 2\n\nj 3 4"
    assert element.metadata.text_as_html == (
        "<table><tr><td>a</td><td>b</td><td>Unnamed: 2</td></tr>"
        "<tr><td>idx</td><td/><td/></tr>"
        "<tr><td>i</td><td>1</td><td>2</td></tr>"
        "<tr><td>j</td><td>3</td><td>4</td></tr></table>"
    )


def test_partition_csv_counts_the_cells_of_a_wide_record_after_the_first(
    mocker: MockFixture, monkeypatch: pytest.MonkeyPatch
):
    # -- the last record is 1,000 fields wide, so the table is 10 rows x 1,000 columns --
    data = b"a,b\n" + b"1,2\n" * 8 + b"x" + b"," * 999 + b"\n"

    monkeypatch.setenv("CSV_MAX_CELLS", str(10 * 1000))
    element = partition_csv(file=io.BytesIO(data))[0]
    assert element.metadata.text_as_html is not None
    assert element.metadata.text_as_html.count("<td") == 10 * 1000

    monkeypatch.setenv("CSV_MAX_CELLS", str(10 * 1000 - 1))
    read_csv_ = mocker.patch.object(pd, "read_csv")
    with pytest.raises(UnprocessableEntityError, match="1,000 columns"):
        partition_csv(file=io.BytesIO(data))
    read_csv_.assert_not_called()


def _random_csv(rng: random.Random) -> tuple[bytes, list[list[str]]]:
    """A CSV file of random records, and the cells Pandas reads from each record.

    Fields mix plain and quoted text, quoted delimiters, line breaks and doubled quotes, a quote
    inside an unquoted field, and text after the closing quote; records are separated by "\n" or
    "\r\n", with blank lines between them and sometimes a byte-order mark first.
    """
    fields: list[tuple[str, str]] = [  # -- (as written, as read) --
        ("plain", "plain"),
        ("", ""),
        ('"a,b"', "a,b"),
        ('"line\nbreak"', "line\nbreak"),
        ('"say ""hi"""', 'say "hi"'),
        ('x"y', 'x"y'),
        ('"ab"cd', "abcd"),
        ('""', ""),
    ]
    newline = rng.choice(["\n", "\r\n"])
    lines: list[str] = []
    records: list[list[str]] = []
    for _ in range(rng.randint(1, 12)):
        record = [rng.choice(fields) for _ in range(rng.randint(1, 6))]
        if len(record) == 1 and record[0][0] in ("", '""'):
            record = [fields[0]]  # -- a lone empty field is a blank line, which Pandas skips --
        lines.append(",".join(written for written, _ in record))
        records.append([read for _, read in record])
        if rng.random() < 0.2:
            lines.append("")
    text = newline.join(lines) + rng.choice(["", newline])
    return (("﻿" if rng.random() < 0.2 else "") + text).encode(), records


@pytest.mark.parametrize("chunk_size", [1, 3, 1 << 16])
@pytest.mark.parametrize("seed", range(25))
def test_check_cell_count_measures_the_widest_record_pandas_reads(
    seed: int, chunk_size: int, monkeypatch: pytest.MonkeyPatch
):
    data, records = _random_csv(random.Random(seed))
    widest = max(map(len, records))
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", chunk_size)

    n_columns = check_cell_count(io.BytesIO(data), ",", None)
    frame = read_delimited_text(
        io.BytesIO(data), sep=",", header=None, encoding=None, n_columns=n_columns
    )

    assert n_columns == (widest if widest > len(records[0]) else None)
    assert frame.values.tolist() == [
        [cell.replace("\r\n", "\n") for cell in record] + [""] * (widest - len(record))
        for record in records
    ]


@pytest.mark.parametrize("sep", [",", None])
@pytest.mark.parametrize(
    "data",
    [
        b"a,a,b,a\n1,2,3,4\n",  # -- a repeated label is read as written --
        b",x,,\n1,2,3,4\n",  # -- an empty header cell is labeled "Unnamed: <i>" --
        b"a,,a\n1,2,3\n",  # -- a repeated label beside an empty header cell --
        b'"a,b","say ""hi""","line\nbreak"\n1,2,3\n',  # -- quoted delimiter, quote and newline --
        b" a , b \n1,2\n",  # -- spaces around a label are kept --
        b"a,a.1,a\n1,2,3\n",  # -- a label that looks like a renamed repeat --
        b"Unnamed: 1,\n1,2\n",  # -- a label that looks like an empty cell's --
        b'"  "\nx\n',  # -- a header of one cell of only spaces --
        b"a,b,c\n",  # -- a header and no data rows --
    ],
)
def test_read_delimited_text_labels_a_header_as_the_read_without_a_width_does(
    data: bytes, sep: str | None
):
    expected = read_delimited_text(io.BytesIO(data), sep=sep, header=0, encoding=None)
    n_columns = len(expected.columns)

    frame = read_delimited_text(
        io.BytesIO(data), sep=sep, header=0, encoding=None, n_columns=n_columns
    )

    assert list(frame.columns) == list(expected.columns)
    assert frame.values.tolist() == expected.values.tolist()


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize(
    ("partitioner", "sep"), [(partition_csv, ","), (partition_csv, "\t"), (partition_tsv, "\t")]
)
def test_wider_logical_records_match_explicit_padding_at_the_cell_limit(
    partitioner, sep: str, include_header: bool, monkeypatch: pytest.MonkeyPatch
):
    # The final field spans chunks and physical lines. Only separators outside quotes add cells.
    rows = ["id|label", "01|first", "02|second", '03|"one||""two""\r\nthree"|last']
    data = ("\r\n".join(rows)).replace("|", sep).encode()
    padded = ("\r\n".join([row + "|" for row in rows[:3]] + rows[3:])).replace("|", sep).encode()
    monkeypatch.setattr(csv_module, "_CSV_CHUNK_CHARS", 3)
    monkeypatch.setenv("CSV_MAX_CELLS", "12")

    (control,) = partitioner(file=io.BytesIO(padded), include_header=include_header)
    (table,) = partitioner(file=io.BytesIO(data), include_header=include_header)

    assert table.text == control.text
    assert table.metadata.text_as_html == control.metadata.text_as_html
    assert table.metadata.text_as_html.count("<td") == 12
    assert "01 first" in table.text
    assert table.text.endswith("three last")

    monkeypatch.setenv("CSV_MAX_CELLS", "11")
    with pytest.raises(UnprocessableEntityError, match="4 rows x 3 columns"):
        partitioner(file=io.BytesIO(data), include_header=include_header)


@skip_if_parser_drops_control_characters
@pytest.mark.parametrize(("partitioner", "sep"), [(partition_csv, ","), (partition_tsv, "\t")])
@pytest.mark.parametrize("control", ["\x0b", "\x0c", "\x16"])
def test_control_characters_in_cells_preserve_both_words(partitioner, sep: str, control: str):
    """A control character inside a cell acts like a space with or without HTML."""
    data = f"id{sep}note\n1{sep}one{control}two\n2{sep}fine\n".encode()

    (table,) = partitioner(file=io.BytesIO(data), infer_table_structure=True)
    (plain,) = partitioner(file=io.BytesIO(data), infer_table_structure=False)

    assert table.text == plain.text == "id note\n\n1 one two\n\n2 fine"
    assert "<td>one two</td>" in table.metadata.text_as_html
    assert plain.metadata.text_as_html is None


class _Pipe(io.RawIOBase):
    """A readable stream that cannot seek, like the read end of a pipe."""

    def __init__(self, data: bytes) -> None:
        """Hold `data` as the bytes the stream yields."""
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        """Report the stream as readable, as a pipe's read end is."""
        return True

    def seekable(self) -> bool:
        """Report the stream as not seekable, as a pipe's read end is."""
        return False

    def readinto(self, buffer: Any) -> int:
        """Fill `buffer` from the held bytes; 0 once they are exhausted."""
        chunk = self._data.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


class _ReaderWithoutSeekable:
    """A readable, rewinding adapter that does not provide the optional `seekable()` query."""

    def __init__(self, stream: io.BytesIO) -> None:
        """Wrap `stream`, exposing its reads and seeks and nothing else."""
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        """Read up to `size` bytes of the wrapped stream."""
        return self._stream.read(size)

    def readline(self, size: int = -1) -> bytes:
        """Read one line of up to `size` bytes of the wrapped stream."""
        return self._stream.readline(size)

    def readlines(self, hint: int = -1) -> list[bytes]:
        """Read the lines of the wrapped stream, at least until `hint` bytes."""
        return self._stream.readlines(hint)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Move the wrapped stream's position; the new position."""
        return self._stream.seek(offset, whence)

    def tell(self) -> int:
        """The wrapped stream's position."""
        return self._stream.tell()


class _ReaderRaisingWouldBlock(io.RawIOBase):
    """A readable stream that cannot seek and whose every read raises `BlockingIOError`."""

    def readable(self) -> bool:
        """Report the stream as readable."""
        return True

    def seekable(self) -> bool:
        """Report the stream as not seekable."""
        return False

    def readinto(self, buffer: Any) -> int:
        """Raise, as a non-blocking stream set to raise on a would-block read does."""
        raise BlockingIOError


@pytest.fixture
def spooled_copies(monkeypatch: pytest.MonkeyPatch) -> list[IO[bytes]]:
    """Every temporary file `partition_csv()` copies a `file` that cannot seek to."""
    copies: list[IO[bytes]] = []
    spooled_temporary_file = tempfile.SpooledTemporaryFile

    def recording_spooled_temporary_file(*args: Any, **kwargs: Any) -> IO[bytes]:
        """Make the spooled temporary file as `tempfile` would, and record it in `copies`."""
        copy = spooled_temporary_file(*args, **kwargs)
        copies.append(copy)
        return copy

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", recording_spooled_temporary_file)
    return copies


@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("text", ["a,b\n1,2\n", "a;b\n1;2\n"])
def test_partition_csv_reads_a_stream_that_cannot_seek(text: str, include_header: bool):
    """A stream that cannot seek partitions into the table the same bytes give from a `BytesIO`."""
    (expected,) = partition_csv(file=io.BytesIO(text.encode()), include_header=include_header)
    (actual,) = partition_csv(
        file=io.BufferedReader(_Pipe(text.encode())), include_header=include_header
    )

    assert actual.text == expected.text == "a b\n\n1 2"
    assert actual.metadata.text_as_html == expected.metadata.text_as_html


@pytest.mark.parametrize("include_header", [False, True])
def test_partition_csv_keeps_a_wider_row_from_a_stream_that_cannot_seek(include_header: bool):
    """The width the size check measures on the copy is the width the read gets from it (#4683)."""
    data = b"a,b\n1,2,3\n"

    (expected,) = partition_csv(file=io.BytesIO(data), include_header=include_header)
    (actual,) = partition_csv(file=io.BufferedReader(_Pipe(data)), include_header=include_header)

    assert actual.text == expected.text
    assert actual.text == ("a b Unnamed: 2\n\n1 2 3" if include_header else "a b\n\n1 2 3")
    assert actual.metadata.text_as_html == expected.metadata.text_as_html


def test_partition_csv_from_a_real_pipe(spooled_copies: list[IO[bytes]]):
    """A real pipe's read end is consumed once, left open, and its copy is closed."""
    reader_fd, writer_fd = os.pipe()
    with os.fdopen(writer_fd, "wb") as writer:
        writer.write(b"a,b\n1,2\n")
    with os.fdopen(reader_fd, "rb") as reader:
        assert not reader.seekable()

        (table,) = partition_csv(file=reader)

        assert table.text == "a b\n\n1 2"
        # -- the stream is consumed and left open for its caller, and its copy is gone --
        assert reader.read() == b""
        assert not reader.closed
    assert len(spooled_copies) == 1
    assert spooled_copies[0].closed


@pytest.mark.skipif(sys.platform == "win32", reason="a non-blocking pipe read is a POSIX behaviour")
@pytest.mark.parametrize("prefix", [b"", b"a,b\n1,2\n"], ids=["before-any-bytes", "after-a-prefix"])
def test_partition_csv_rejects_a_stream_whose_read_would_block(
    prefix: bytes, spooled_copies: list[IO[bytes]]
):
    """A non-blocking stream whose read would block is refused, not read as a prefix of itself."""
    reader_fd, writer_fd = os.pipe()
    os.set_blocking(reader_fd, False)
    with (
        os.fdopen(writer_fd, "wb", buffering=0) as writer,
        os.fdopen(reader_fd, "rb", buffering=0) as reader,
    ):
        assert not reader.seekable()
        writer.write(prefix)

        # -- a read with nothing to return gives `None` here, which must not pass for end-of-file --
        with pytest.raises(ValueError, match="blocking"):
            partition_csv(file=reader)

        # -- the stream is left open, and a later write is still there for its caller to read --
        writer.write(b"3,4\n")
        assert reader.read() == b"3,4\n"
        assert not reader.closed
    assert len(spooled_copies) == 1
    assert spooled_copies[0].closed


@pytest.mark.skipif(sys.platform == "win32", reason="a non-blocking pipe read is a POSIX behaviour")
def test_partition_csv_reads_a_nonblocking_pipe_whose_writer_has_closed():
    """A non-blocking stream with all its data readable through EOF partitions like any other."""
    reader_fd, writer_fd = os.pipe()
    os.set_blocking(reader_fd, False)
    with os.fdopen(writer_fd, "wb") as writer:
        writer.write(b"a,b\n1,2\n")
    with os.fdopen(reader_fd, "rb", buffering=0) as reader:
        assert not reader.seekable()

        (table,) = partition_csv(file=reader)

        assert table.text == "a b\n\n1 2"
        assert reader.read() == b""
        assert not reader.closed


def test_partition_csv_propagates_a_read_that_raises_would_block(spooled_copies: list[IO[bytes]]):
    """A read that raises `BlockingIOError` rather than returning `None` propagates as it is."""
    stream = _ReaderRaisingWouldBlock()

    with pytest.raises(BlockingIOError):
        partition_csv(file=cast(IO[bytes], stream))

    assert not stream.closed
    assert len(spooled_copies) == 1
    assert spooled_copies[0].closed


def test_partition_csv_closes_the_copy_it_made_when_the_size_check_rejects_the_stream(
    monkeypatch: pytest.MonkeyPatch, spooled_copies: list[IO[bytes]]
):
    """The size check reads the copy before Pandas does, and the copy is closed when it raises."""
    monkeypatch.setenv("CSV_MAX_CELLS", "3")

    with pytest.raises(UnprocessableEntityError, match="CSV_MAX_CELLS"):
        partition_csv(file=io.BufferedReader(_Pipe(b"a,b\n1,2\n")))

    assert len(spooled_copies) == 1
    assert spooled_copies[0].closed


def test_partition_csv_rewinds_a_file_that_can_seek_and_copies_none_of_it(
    spooled_copies: list[IO[bytes]],
):
    """A seekable `file` is read from its start wherever it was left, then rewound; no copy."""
    stream = io.BytesIO(b"a,b\n1,2\n")
    stream.seek(3)  # -- left partway through the first record by an earlier reader --

    (table,) = partition_csv(file=stream)

    assert table.text == "a b\n\n1 2"
    assert stream.tell() == 0
    assert not stream.closed
    assert spooled_copies == []


def test_partition_csv_rewinds_a_reader_without_a_seekable_query(
    spooled_copies: list[IO[bytes]],
):
    """A reader with no `seekable()` query is rewound exactly as a seekable one is."""
    stream = io.BytesIO(b"a,b\n1,2\n")
    reader = _ReaderWithoutSeekable(stream)
    reader.seek(3)  # -- left partway through the first record by an earlier reader --

    (table,) = partition_csv(file=cast(IO[bytes], reader))

    assert table.text == "a b\n\n1 2"
    assert stream.tell() == 0
    assert not stream.closed
    assert spooled_copies == []


@pytest.mark.parametrize(
    ("contents", "expected_text"),
    [
        (b"sep=;\nItem;Price\nTea;1,50\n", "Item Price\n\nTea 1,50"),
        (b"sep=;\r\nItem;Price\r\nTea;1,50\r\n", "Item Price\n\nTea 1,50"),
        (b"SEP=;\rItem;Price\rTea;1,50\r", "Item Price\n\nTea 1,50"),
        (b"sep=,\nItem,Price\nTea,2\n", "Item Price\n\nTea 2"),
        # -- delimiters that are not found by sniffing --
        (b"sep=\t\nItem\tPrice\nTea\t2\n", "Item Price\n\nTea 2"),
        (b"sep=^\nItem^Price\nTea^2\n", "Item Price\n\nTea 2"),
        # -- the comma of a number does not outweigh the delimiter the file states --
        (b"sep=|\nTea|1,50\n", "Tea 1,50"),
        # -- Excel quotes the line when it saves the file again --
        (b'"sep=;"\nItem;Price\nTea;2\n', "Item Price\n\nTea 2"),
        (b"\xef\xbb\xbfsep=;\nItem;Price\nTea;2\n", "Item Price\n\nTea 2"),
        ("sep=;\nItem;Price\nTea;2\n".encode("utf-16"), "Item Price\n\nTea 2"),
    ],
)
@pytest.mark.parametrize("include_header", [False, True])
def test_partition_csv_reads_the_delimiter_from_the_sep_line_of_excel(
    contents: bytes, expected_text: str, include_header: bool
):
    (table,) = partition_csv(file=io.BytesIO(contents), include_header=include_header)

    assert table.text == expected_text


@pytest.mark.parametrize(
    ("contents", "expected_text"),
    [
        (b"sep=1\nsep=2\n", "sep=1\n\nsep=2"),
        (b"sep=;x;y\n1;2;3\n", "sep= x y\n\n1 2 3"),
        (b"a;b\nsep=;\n", "a b\n\nsep="),
    ],
)
def test_partition_csv_keeps_other_text_that_looks_like_a_sep_line(
    contents: bytes, expected_text: str
):
    (table,) = partition_csv(file=io.BytesIO(contents))

    assert table.text == expected_text


def test_partition_csv_keeps_a_row_wider_than_the_first_after_a_sep_line():
    (table,) = partition_csv(file=io.BytesIO(b"sep=;\nItem;Price\nTea;2;new\n"))

    assert table.text == "Item Price\n\nTea 2 new"


def test_partition_csv_finds_a_sep_line_split_across_reads():
    class _OneByteAtATime(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(1)

    (table,) = partition_csv(file=_OneByteAtATime(b'\xef\xbb\xbf"sep=;"\r\na;b\r\n1;2\r\n'))

    assert table.text == "a b\n\n1 2"


@pytest.mark.parametrize("sep_line", [b"sep=;\n", b'"sep=;"\r\n'])
@pytest.mark.parametrize("bytes_per_read", [1, None])
def test_partition_csv_drops_a_byte_order_mark_after_a_sep_line(
    sep_line: bytes, bytes_per_read: int | None
):
    class _ShortReads(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(bytes_per_read or size)

    contents = sep_line + b'\xef\xbb\xbf"a;b";c\nx;y;z\n'

    (table,) = partition_csv(file=_ShortReads(contents))

    assert table.text == "a;b c\n\nx y z"


def test_partition_csv_skips_only_the_first_of_two_sep_lines():
    class _OneByteAtATime(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(1)

    (table,) = partition_csv(file=_OneByteAtATime(b'"sep=;"\r\nsep=,;x\n1;2\n'))

    assert table.text == "sep=, x\n\n1 2"


@pytest.mark.parametrize("delimiter", [",", ";", "|"])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_partition_csv_splits_columns_below_a_title_line(delimiter: str, gap: str):
    rows = [["name", "qty", "price"], ["pen", "1", "2"], ["ink", "3", "4"]]
    content = "Sales report" + gap + "".join(delimiter.join(row) + "\n" for row in rows)

    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    assert "<tr><td>name</td><td>qty</td><td>price</td></tr>" in table.metadata.text_as_html
    assert "<tr><td>ink</td><td>3</td><td>4</td></tr>" in table.metadata.text_as_html


@pytest.mark.parametrize(
    "content",
    [
        b"Notes\nfirst, second, and third\nred, green, and blue\n",
        b"Name\nDoe,Jane\nRoe,Rich\n",
        b"Title\na,b,c\nplain line\n",
    ],
)
def test_partition_csv_keeps_one_column_when_the_lines_below_are_not_a_table(content: bytes):
    (table,) = partition_csv(file=io.BytesIO(content))

    assert table.metadata.text_as_html.count("<td>") == 3


@pytest.mark.parametrize(
    "content",
    [b"Population\n1,234,567\n2,345,678\n", b"Total\n$1,234,567\n$2,345,678"],
)
def test_partition_csv_keeps_grouped_numbers_below_a_title_in_one_column(content: bytes):
    (table,) = partition_csv(file=io.BytesIO(content))

    assert table.metadata.text_as_html.count("<td>") == 3


@pytest.mark.parametrize("end", ["\n", ""])
def test_partition_csv_keeps_decimal_commas_below_a_title(end: str):
    content = "Bericht\nStift;1,5;2,50\nTinte;3,0;4,00" + end

    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    assert "<tr><td>Stift</td><td>1,5</td><td>2,50</td></tr>" in table.metadata.text_as_html
    assert "<tr><td>Tinte</td><td>3,0</td><td>4,00</td></tr>" in table.metadata.text_as_html


@pytest.mark.parametrize("end", ["\n", ""])
@pytest.mark.parametrize("bytes_per_read", [1, 7, None])
def test_partition_csv_finds_the_table_below_a_title_however_the_file_is_read(
    end: str, bytes_per_read: int | None
):
    class _ShortReads(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(bytes_per_read or size)

    content = b"Sales report\nname;qty;price\npen;1;2\nink;3;4" + end.encode()

    (table,) = partition_csv(file=_ShortReads(content))

    assert "<tr><td>name</td><td>qty</td><td>price</td></tr>" in table.metadata.text_as_html
    assert "<tr><td>ink</td><td>3</td><td>4</td></tr>" in table.metadata.text_as_html


@pytest.mark.parametrize("end", ["\n", ""])
@pytest.mark.parametrize(
    "rows",
    [
        [["1,5", "2,50"], ["3,0", "4,00"]],
        [["Stift", "1,5 EUR", "2,50 EUR"], ["Tinte", "3,0 EUR", "4,00 EUR"]],
        [["1,5 kg", "2,50 EUR"], ["3,0 kg", "4,00 EUR"]],
    ],
)
def test_partition_csv_keeps_decimal_comma_cells_whole_below_a_title(
    rows: list[list[str]], end: str
):
    content = "Werte\n" + "\n".join(";".join(row) for row in rows) + end

    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    for row in rows:
        cells = "".join(f"<td>{cell}</td>" for cell in row)
        assert f"<tr>{cells}</tr>" in table.metadata.text_as_html


@pytest.mark.parametrize(
    "content",
    [
        b"Weight\n1,234,567 kg\n2,345,678 kg\n",
        b"Cost\nINR 1,234,567\nINR 2,345,678",
        b"Area\nTotal: 1,234,567.5 m2\nTotal: 2,345,678.5 m2\n",
    ],
)
def test_partition_csv_keeps_grouped_numbers_with_units_in_one_column(content: bytes):
    (table,) = partition_csv(file=io.BytesIO(content))

    assert table.metadata.text_as_html.count("<td>") == 3


def test_csv_reader_collects_its_sample_in_linear_work_over_short_reads():
    class _CountingDeque(collections.deque):
        visited = 0

        def __iter__(self):
            for item in super().__iter__():
                _CountingDeque.visited += 1
                yield item

    class _OneByteAtATime(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return super().read(1)

    content = b"Sales report\n" + b"a;b;c\n" * 2000
    reader = _LoneCarriageReturnReader(_OneByteAtATime(content), "utf-8")
    reader._chunks = _CountingDeque()

    assert reader.sniff_delimiter() == ";"
    assert _CountingDeque.visited <= 4 * len(content)


@pytest.mark.parametrize("end", ["\n", ""])
@pytest.mark.parametrize(
    "content",
    [
        "Notes\nCall Bob; he is out\nShip it; it is late",
        "Notes\nred | green\nblue | black",
        "Preise\n1,50 bis 2,50\n3,00 bis 4,00",
        "Revenue\n2024 Q1: 1,234,567\n2024 Q2: 2,345,678",
        "Notes\nCall Bob; he is out\nShip it; it is late\nPaid 1,500 today; thanks",
        "Notes\nCall Bob | he is out\nPaid 1,500 today | thanks",
        "Preise\n1,50 bis 2,50\n3,00 bis 4,00\n5,- bis 6,50",
        # -- the trade-off: bare numbers under a title cannot be told from grouped numbers --
        "Totals\n1,234,567\n2,345,678",
        "Scores\n10,200,300\n40,500,600",
    ],
)
def test_partition_csv_does_not_split_values_below_a_title(content: str, end: str):
    (table,) = partition_csv(file=io.BytesIO((content + end).encode()))

    html = table.metadata.text_as_html
    assert html.count("<td>") == html.count("<tr>") == content.count("\n") + 1


@pytest.mark.parametrize("delimiter", [",", ";", "|"])
def test_partition_csv_splits_columns_of_a_long_table_below_a_title(delimiter: str):
    rows = [["name", "qty", "price"]] + [["pen", "1", "2"]] * 200
    content = "Sales report\n" + "".join(delimiter.join(row) + "\n" for row in rows)

    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    html = table.metadata.text_as_html
    assert html.count("<tr><td>pen</td><td>1</td><td>2</td></tr>") == len(rows) - 1
    assert "<tr><td>name</td><td>qty</td><td>price</td></tr>" in html


def test_partition_csv_labels_the_columns_from_a_title_line_when_including_the_header():
    content = b"Sales report\nname,qty,price\npen,1,2\n"

    (table,) = partition_csv(file=io.BytesIO(content), include_header=True)

    assert table.text.startswith("Sales report Unnamed: 1 Unnamed: 2")
    assert "name qty price" in table.text


@pytest.mark.parametrize("end", ["\n", ""])
@pytest.mark.parametrize("delimiter", [";", "|", "\t"])
def test_partition_csv_keeps_one_column_of_pairs_below_a_title(delimiter: str, end: str):
    content = f"Versions\n1{delimiter}2\n3{delimiter}4{end}"

    (table,) = partition_csv(file=io.BytesIO(content.encode()))

    assert table.metadata.text_as_html.count("<td>") == 3


def test_partition_csv_splits_quoted_decimals_below_a_title():
    # -- the whole-file sniff decides this one: the title rule sees the quoted cells masked --
    content = b'Werte\n"1,5";"2,50"\n"3,0";"4,00"\n'

    (table,) = partition_csv(file=io.BytesIO(content))

    assert "<tr><td>1,5</td><td>2,50</td></tr>" in table.metadata.text_as_html
    assert "<tr><td>3,0</td><td>4,00</td></tr>" in table.metadata.text_as_html
