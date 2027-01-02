from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path

import pytest
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    assert_round_trips_through_JSON,
    example_doc_path,
    find_text_in_elements,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import NarrativeText, Text, Title
from unstructured.file_utils import file_conversion
from unstructured.file_utils.file_conversion import ORG_TO_HTML_TEMPLATE
from unstructured.partition.org import partition_org


def test_partition_org_from_filename():
    elements = partition_org(example_doc_path("README.org"))

    assert elements[0] == Title("Example Docs")
    assert elements[0].metadata.filetype == "text/org"


def test_partition_org_from_file():
    with open(example_doc_path("README.org"), "rb") as f:
        elements = partition_org(file=f)

    assert elements[0] == Title("Example Docs")


def test_partition_org_keeps_the_title_block_and_abstract():
    org = (
        b"#+TITLE: Migration plan: $5 & *more*\n"
        b"#+SUBTITLE: Second draft\n"
        b"#+AUTHOR: Jane Doe\n"
        b"#+DATE: 2026-03-01\n\n"
        b"#+begin_abstract\n"
        b"We move the billing database to the new cluster in March.\n"
        b"#+end_abstract\n\n"
        b"* Schedule\n"
    )

    assert partition_org(file=io.BytesIO(org)) == [
        Title("Migration plan: $5 & more"),
        Text("Second draft"),
        Text("Jane Doe"),
        Text("2026-03-01"),
        NarrativeText("We move the billing database to the new cluster in March."),
        Title("Schedule"),
    ]


def test_partition_org_adds_only_the_fields_the_file_has():
    org = b"#+AUTHOR: Jane Doe\n\nThe first tables move in March.\n"

    assert partition_org(file=io.BytesIO(org)) == [
        Text("Jane Doe"),
        NarrativeText("The first tables move in March."),
    ]


# -- a file name can't contain "?" on Windows --
@pytest.mark.parametrize("folder", ["a%2Fb", "a#b", *(["a?b"] if os.name != "nt" else [])])
def test_partition_org_works_when_the_temp_path_has_url_characters(
    folder: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    temp_dir = tmp_path / folder
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))

    assert partition_org(file=io.BytesIO(b"#+TITLE: Migration plan\n")) == [Title("Migration plan")]
    assert list(temp_dir.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="the extra slash names a network share on Windows")
def test_partition_org_works_when_the_install_path_looks_like_a_url(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(file_conversion, "ORG_TO_HTML_TEMPLATE", Path(f"/{ORG_TO_HTML_TEMPLATE}"))

    assert partition_org(file=io.BytesIO(b"#+TITLE: Migration plan\n")) == [Title("Migration plan")]


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_org_from_filename_gets_filename_from_filename_arg():
    elements = partition_org(example_doc_path("README.org"))

    assert len(elements) > 0
    assert all(e.metadata.filename == "README.org" for e in elements)


def test_partition_org_from_file_gets_filename_None():
    with open(example_doc_path("README.org"), "rb") as f:
        elements = partition_org(file=f)

    assert len(elements) > 0
    assert all(e.metadata.filename is None for e in elements)


def test_partition_org_from_filename_prefers_metadata_filename():
    elements = partition_org(example_doc_path("README.org"), metadata_filename="orig-name.org")

    assert len(elements) > 0
    assert all(element.metadata.filename == "orig-name.org" for element in elements)


def test_partition_org_from_file_prefers_metadata_filename():
    with open(example_doc_path("README.org"), "rb") as f:
        elements = partition_org(file=f, metadata_filename="orig-name.org")

    assert all(e.metadata.filename == "orig-name.org" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_org_gets_the_ORG_MIME_type_in_metadata_filetype():
    ORG_MIME_TYPE = "text/org"
    elements = partition_org(example_doc_path("README.org"))
    assert all(e.metadata.filetype == ORG_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{ORG_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_org_from_filename_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2024-06-14T16:01:29"
    mocker.patch(
        "unstructured.partition.org.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_org(example_doc_path("README.org"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_org_from_file_gets_last_modified_None():
    with open(example_doc_path("README.org"), "rb") as f:
        elements = partition_org(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_org_from_filename_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2020-08-04T06:11:47"
    metadata_last_modified = "2024-06-14T16:01:29"
    mocker.patch(
        "unstructured.partition.org.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_org(
        example_doc_path("README.org"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_org_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("README.org"), "rb") as f:
        elements = partition_org(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_partition_org_with_json():
    elements = partition_org(example_doc_path("README.org"))
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_by_title_on_partition_org():
    file_path = example_doc_path("README.org")
    elements = partition_org(file_path)
    chunk_elements = partition_org(file_path, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_org_element_metadata_has_languages():
    elements = partition_org(example_doc_path("README.org"))
    assert elements[0].metadata.languages == ["eng"]


def test_partition_org_respects_detect_language_per_element():
    elements = partition_org(
        example_doc_path("language-docs/eng_spa_mult.org"), detect_language_per_element=True
    )
    langs = [element.metadata.languages for element in elements]
    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]


def test_org_wont_include_external_files():
    # Make sure our import file is in place (otherwise the import fails silently and test passes)
    assert Path(example_doc_path("file_we_dont_want_imported")).exists()
    elements = partition_org(example_doc_path("README-w-include.org"))
    # The partition should contain some elements
    assert elements
    # We find something we expect to find from file we partitioned directly
    assert find_text_in_elements("instructions", elements)
    # But we don't find something from the file included within the file we partitioned directly
    assert not find_text_in_elements("wombat", elements)


def test_partition_org_leaves_out_the_link_back_from_a_footnote(tmp_path: Path):
    file_path = tmp_path / "footnote.org"
    file_path.write_text(
        "Tea is popular[fn:1].\n\n[fn:1] It is the second most consumed drink.\n", encoding="utf-8"
    )

    footnote = partition_org(str(file_path))[-1]

    assert footnote.text == "It is the second most consumed drink."
    assert footnote.metadata.link_urls is None
