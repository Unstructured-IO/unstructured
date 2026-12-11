import base64

import pytest

from unstructured.chunking.base import SPLIT_ORIG_ELEMENTS_MAX_CHARS
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import Image
from unstructured.partition.html import partition_html

PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGPkEpFjYGBgYmBgYGBg"
    "AAAC5gBAXKUgWwAAAABJRU5ErkJggg=="
)


@pytest.mark.parametrize("attribute", ["src", "data-src"])
@pytest.mark.parametrize(
    "source",
    [
        f"data:image/png;base64,{PNG_BASE64}",
        f"data:image/png;name=logo;base64,{PNG_BASE64}",
        f"data:image/png;charset=utf-8;name=logo;base64,{PNG_BASE64}",
        f"DATA:IMAGE/PNG;BASE64,{PNG_BASE64}",
        "data:image/png;base64," + PNG_BASE64.replace("iVB", "%69%56%42").replace("=", "%3D"),
        "data:image/png;base64," + PNG_BASE64[:40] + "\n" + PNG_BASE64[40:],
        f"data:image/png;base64,{PNG_BASE64}#preview",
    ],
    ids=["plain", "parameter", "multiple-parameters", "case", "escaped", "wrapped", "fragment"],
)
def test_data_image_urls_preserve_the_complete_decodable_payload(attribute, source):
    elements = partition_html(
        text=f'<html><body><img {attribute}="{source}" alt="logo"></body></html>',
        languages=[""],
        extract_image_block_to_payload=True,
        extract_image_block_types=["Image"],
    )

    assert len(elements) == 1
    element = elements[0]
    assert isinstance(element, Image)
    assert element.text == "logo"
    assert element.metadata.image_mime_type == "image/png"
    assert element.metadata.image_url is None
    assert base64.b64decode(element.metadata.image_base64) == base64.b64decode(PNG_BASE64)
    assert element.metadata.image_base64.replace("\n", "") == PNG_BASE64


@pytest.mark.parametrize(
    "source",
    [
        "https://example.com/logo.png",
        "data:image/svg+xml,%3Csvg%3E%3C/svg%3E",
        "data:text/plain;base64,dGV4dA==",
        "data:image/png;base64=parameter,not-base64-data",
    ],
)
def test_other_image_sources_keep_their_url(source):
    elements = partition_html(
        text=f'<html><body><img src="{source}" alt="logo"></body></html>',
        languages=[""],
        extract_image_block_to_payload=True,
        extract_image_block_types=["Image"],
    )

    assert len(elements) == 1
    assert elements[0].metadata.image_url == source
    assert elements[0].metadata.image_base64 is None
    assert elements[0].metadata.image_mime_type is None


@pytest.mark.parametrize("attribute", ["src", "data-src"])
@pytest.mark.parametrize(
    "source",
    [
        f"data:image/png;base64,{PNG_BASE64}",
        f"data:image/png;name=logo;base64,{PNG_BASE64}",
        f"DATA:IMAGE/PNG;BASE64,{PNG_BASE64}",
    ],
    ids=["plain", "parameter", "case"],
)
@pytest.mark.parametrize(
    "options",
    [
        {},
        {"extract_image_block_to_payload": True},
        {"extract_image_block_types": ["Image"]},
        {"extract_image_block_to_payload": True, "extract_image_block_types": []},
    ],
    ids=["default", "payload-only", "type-only", "empty-types"],
)
def test_data_image_payloads_still_require_explicit_extraction(attribute, source, options):
    elements = partition_html(
        text=f'<html><body><img {attribute}="{source}" alt="logo"></body></html>',
        languages=[""],
        **options,
    )

    assert len(elements) == 1
    assert elements[0].metadata.image_base64 is None
    assert elements[0].metadata.image_mime_type is None
    assert elements[0].metadata.image_url == source
    metadata = elements[0].to_dict()["metadata"]
    assert metadata["image_url"] == source
    assert "image_base64" not in metadata
    assert "image_mime_type" not in metadata


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title], ids=["basic", "by-title"])
@pytest.mark.parametrize(
    "prefix",
    ["data:image/png;base64,", "data:image/png;name=logo;base64,", "DATA:IMAGE/PNG;BASE64,"],
    ids=["plain", "parameter", "case"],
)
@pytest.mark.parametrize("large_source", [False, True], ids=["small", "large"])
@pytest.mark.parametrize(
    "options",
    [{}, {"extract_image_block_to_payload": True}, {"extract_image_block_types": ["Image"]}],
    ids=["default", "payload-only", "type-only"],
)
def test_chunking_bounds_repeated_inline_image_sources(chunker, prefix, large_source, options):
    payload = PNG_BASE64 + ("AAAA" * (SPLIT_ORIG_ELEMENTS_MAX_CHARS // 4) if large_source else "")
    source = prefix + payload
    alt_text = "A detailed description of this image. " * 6
    elements = partition_html(
        text=f'<html><body><img src="{source}" alt="{alt_text}"></body></html>',
        languages=[""],
        **options,
    )
    original = elements[0].to_dict()

    chunks = chunker(elements, max_characters=80)

    assert len(chunks) > 1
    assert " ".join(chunk.text for chunk in chunks) == alt_text.strip()
    if large_source:
        assert all(chunk.metadata.orig_elements is None for chunk in chunks)
        assert all("orig_elements" not in chunk.to_dict()["metadata"] for chunk in chunks)
    else:
        assert all(chunk.metadata.orig_elements == elements for chunk in chunks)
        assert all(chunk.metadata.orig_elements[0].metadata.image_url == source for chunk in chunks)
    assert elements[0].to_dict() == original
    assert elements[0].metadata.image_url == source
    assert elements[0].metadata.image_base64 is None
