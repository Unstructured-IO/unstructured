"""Auto-partitioning must retain text that happens to start with a PDF marker."""

import io

import pytest

from test_unstructured.unit_utils import ascii_pdf, example_doc_path, long_xref_stream_pdf
from unstructured.documents.elements import Text
from unstructured.file_utils.model import FileType
from unstructured.partition.auto import _PartitionerLoader, partition


@pytest.mark.parametrize("text", ["%PDF-1.7", "%PDF-1.7 is how a PDF starts."])
def test_auto_partition_preserves_plain_text_with_pdf_marker(text: str):
    elements = partition(file=io.BytesIO(text.encode()), content_type="text/plain")

    assert [element.text for element in elements] == [text]
    assert all(element.metadata.filetype == "text/plain" for element in elements)


@pytest.mark.parametrize(
    "suffix",
    [b"\x00", b" " * 2048, b"\x00\t\r\n\f " * 2048, b"\n<html>junk", b"x" * 8192],
    ids=["nul", "long-whitespace", "long-mixed-padding", "html-suffix", "long-nonpadding"],
)
def test_auto_partition_routes_a_pdf_with_a_text_header_to_pdf(suffix: bytes, mocker):
    with open(example_doc_path("pdf/DA-1p.pdf"), "rb") as f:
        file = io.BytesIO(f.read() + suffix)
    partition_pdf = mocker.Mock(return_value=[Text("example PDF text")])
    get_partitioner = mocker.patch.object(_PartitionerLoader, "get", return_value=partition_pdf)

    elements = partition(file=file, content_type="text/html; charset=utf-8")

    get_partitioner.assert_called_once_with(FileType.PDF)
    partition_pdf.assert_called_once()
    assert [element.metadata.filetype for element in elements] == ["application/pdf"]


def test_auto_partition_routes_a_pdf_with_a_long_xref_stream_dictionary(mocker):
    file = io.BytesIO(long_xref_stream_pdf())
    partition_pdf = mocker.Mock(return_value=[Text("example PDF text")])
    get_partitioner = mocker.patch.object(_PartitionerLoader, "get", return_value=partition_pdf)

    elements = partition(file=file, content_type="text/html; charset=utf-8")

    get_partitioner.assert_called_once_with(FileType.PDF)
    partition_pdf.assert_called_once()
    assert [element.metadata.filetype for element in elements] == ["application/pdf"]


@pytest.mark.parametrize("make_pdf", [ascii_pdf, long_xref_stream_pdf])
def test_auto_partition_routes_a_small_pdf_with_a_long_suffix(make_pdf, mocker):
    file = io.BytesIO(make_pdf() + b"x" * (1024 * 1024 + 32))
    partition_pdf = mocker.Mock(return_value=[Text("example PDF text")])
    get_partitioner = mocker.patch.object(_PartitionerLoader, "get", return_value=partition_pdf)

    elements = partition(file=file, content_type="text/html; charset=utf-8")

    get_partitioner.assert_called_once_with(FileType.PDF)
    partition_pdf.assert_called_once()
    assert [element.metadata.filetype for element in elements] == ["application/pdf"]


@pytest.mark.parametrize("large_pdf", [True, False])
def test_auto_partition_routes_inconclusive_parameterized_pdf_like_content(large_pdf, mocker):
    if large_pdf:
        with open(example_doc_path("pdf/layout-parser-paper.pdf"), "rb") as f:
            payload = f.read() + b"x" * (1024 * 1024 + 32)
    else:
        payload = b"%PDF-1.7 is how a PDF starts."
    file = io.BytesIO(payload)
    partition_pdf = mocker.Mock(return_value=[Text("example PDF text")])
    get_partitioner = mocker.patch.object(_PartitionerLoader, "get", return_value=partition_pdf)

    elements = partition(file=file, content_type="text/html; charset=utf-8")

    get_partitioner.assert_called_once_with(FileType.PDF)
    partition_pdf.assert_called_once()
    assert [element.metadata.filetype for element in elements] == ["application/pdf"]
