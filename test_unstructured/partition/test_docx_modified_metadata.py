import io
import os
from pathlib import Path

import docx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn

from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.partition.doc import partition_doc
from unstructured.partition.docx import partition_docx
from unstructured.partition.odt import partition_odt


def document_with_modified(value: str | None) -> io.BytesIO:
    document = docx.Document()
    document.add_paragraph("This readable document has a recorded modification date.")
    properties = document.core_properties._element
    modified = properties.find(qn("dcterms:modified"))
    if value is None:
        properties.remove(modified)
    elif value == "template":
        pass
    elif value == "wrong-root":
        properties.tag = qn("w:document")
    elif value == "missing-part":
        for rel_id, rel in list(document.part.package.rels.items()):
            if rel.reltype == RT.CORE_PROPERTIES:
                del document.part.package.rels[rel_id]
    else:
        modified.text = value
    result = io.BytesIO()
    document.save(result)
    result.seek(0)
    return result


@pytest.mark.parametrize("source", ["filename", "stream"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2023-09-14T04:12:00Z", "2023-09-14T04:12:00+00:00"),
        ("2023-09-14T04:12:00-07:30", "2023-09-14T11:42:00+00:00"),
        ("2023-09-14T04:12:00+05:30", "2023-09-13T22:42:00+00:00"),
    ],
)
def test_partition_docx_prefers_embedded_modified_date_after_file_copy(
    source, value, expected, tmp_path, monkeypatch
):
    stream = document_with_modified(value)
    if source == "filename":
        path = tmp_path / "copied.docx"
        path.write_bytes(stream.getvalue())
        os.utime(path, (1_700_000_000, 1_700_000_000))
        # Treat the fixture as a regular source document rather than a conversion temporary.
        monkeypatch.setattr("unstructured.partition.docx.is_temp_file_path", lambda _: False)
        elements = partition_docx(filename=str(path))
    else:
        elements = partition_docx(file=stream)
    assert elements[0].metadata.last_modified == expected
    assert elements[0].text == "This readable document has a recorded modification date."


@pytest.mark.parametrize("source", ["filename", "stream"])
@pytest.mark.parametrize(
    "value",
    [
        None,
        "missing-part",
        "invalid date",
        "template",
        "wrong-root",
        "1970-01-01T00:00:00Z",
        "",
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
    ],
)
def test_unavailable_embedded_date_keeps_filesystem_or_none_fallback(
    source, value, tmp_path, monkeypatch
):
    stream = document_with_modified(value)
    if source == "filename":
        path = tmp_path / "undated.docx"
        path.write_bytes(stream.getvalue())
        os.utime(path, (1_700_000_000, 1_700_000_000))
        monkeypatch.setattr("unstructured.partition.docx.is_temp_file_path", lambda _: False)
        expected = get_last_modified_date(str(path))
        elements = partition_docx(filename=str(path))
    else:
        expected = None
        elements = partition_docx(file=stream)
    assert elements[0].metadata.last_modified == expected
    assert elements[0].text


@pytest.mark.parametrize("value", ["2023-09-14T04:12:00Z", None, "missing-part", ""])
def test_explicit_modified_date_still_overrides_document_metadata(value):
    elements = partition_docx(
        file=document_with_modified(value), metadata_last_modified="2020-01-02T03:04:05+00:00"
    )
    assert elements[0].metadata.last_modified == "2020-01-02T03:04:05+00:00"


def test_odt_stream_does_not_inherit_conversion_time(monkeypatch):
    def convert(target_dir, filename, file):
        path = Path(target_dir) / "converted.docx"
        path.write_bytes(document_with_modified("2025-01-02T03:04:05Z").getvalue())
        return str(path)

    monkeypatch.setattr("unstructured.partition.odt._convert_odt_to_docx", convert)
    assert partition_odt(file=io.BytesIO(b"odt"))[0].metadata.last_modified is None


def test_doc_stream_does_not_inherit_conversion_time(monkeypatch):
    def convert(source, target_dir, **kwargs):
        path = Path(target_dir) / "document.docx"
        path.write_bytes(document_with_modified("2025-01-02T03:04:05Z").getvalue())

    monkeypatch.setattr("unstructured.partition.doc.convert_office_doc", convert)
    assert partition_doc(file=io.BytesIO(b"doc"))[0].metadata.last_modified is None


def test_libreoffice_core_property_relationship():
    document = docx.Document(document_with_modified("2025-01-02T03:04:05Z"))
    for rel in document.part.package.rels.values():
        if rel.reltype == RT.CORE_PROPERTIES:
            rel._reltype = rel.reltype.replace("/package/", "/officedocument/")
    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    assert partition_docx(file=stream)[0].metadata.last_modified == "2025-01-02T03:04:05+00:00"


@pytest.mark.parametrize("kind", ["DOC", "ODT"])
def test_converted_path_keeps_real_filesystem_date(kind, tmp_path, monkeypatch):
    from unstructured.file_utils.model import FileType

    path = tmp_path / "converted.docx"
    path.write_bytes(document_with_modified("2021-01-02T03:04:05Z").getvalue())
    monkeypatch.setattr("unstructured.partition.docx.is_temp_file_path", lambda _: False)
    elements = partition_docx(str(path), metadata_file_type=FileType[kind], languages=["eng"])
    assert elements[0].metadata.last_modified == get_last_modified_date(str(path))
