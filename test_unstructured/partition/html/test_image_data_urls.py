import base64

import pytest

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
        f"data:image/p\nng;base64,{PNG_BASE64}",
        f"data:image/p\tng;base64,{PNG_BASE64}",
        f"data:image/png;name=logo;base64,{PNG_BASE64}",
        f"data:image/png;charset=utf-8;name=logo;base64,{PNG_BASE64}",
        f"DATA:IMAGE/PNG;BASE64,{PNG_BASE64}",
        "data:image/png;base64," + PNG_BASE64.replace("iVB", "%69%56%42").replace("=", "%3D"),
        "data:image/png;base64," + PNG_BASE64[:40] + "\n" + PNG_BASE64[40:],
        f"data:image/png;base64,{PNG_BASE64}#preview",
        f"data:image/png;base64,{PNG_BASE64[:40]}%0A%20%09%0C%0D{PNG_BASE64[40:]}",
        f"data: image/png;base64 ,{PNG_BASE64}",
        f"data:image/png;flag;base64,{PNG_BASE64}",
        f"data:image/png;name=&quot;a;b&quot;;base64,{PNG_BASE64}",
    ],
    ids=[
        "plain",
        "mime-newline",
        "mime-tab",
        "parameter",
        "multiple-parameters",
        "case",
        "escaped",
        "wrapped",
        "fragment",
        "encoded-space",
        "header-space",
        "flag",
        "quoted",
    ],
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
    assert base64.b64decode(element.metadata.image_base64, validate=True) == base64.b64decode(
        PNG_BASE64
    )
    assert element.metadata.image_base64 == PNG_BASE64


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
        f"data: image/png;flag;base64 ,{PNG_BASE64}",
        f"data:image/png;name=&quot;a;b&quot;;base64,{PNG_BASE64}",
    ],
    ids=["plain", "parameter", "case", "flag", "quoted"],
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
    assert elements[0].metadata.image_url is None
    metadata = elements[0].to_dict()["metadata"]
    assert "image_url" not in metadata
    assert "image_base64" not in metadata
    assert "image_mime_type" not in metadata


@pytest.mark.parametrize("chunker", [chunk_elements, chunk_by_title], ids=["basic", "by-title"])
@pytest.mark.parametrize(
    "prefix",
    ["data:image/png;base64,", "data:image/png;name=logo;base64,", "DATA:IMAGE/PNG;BASE64,"],
    ids=["plain", "parameter", "case"],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"extract_image_block_to_payload": True}, {"extract_image_block_types": ["Image"]}],
    ids=["default", "payload-only", "type-only"],
)
def test_chunking_omits_inline_image_data_without_extraction(chunker, prefix, options):
    source = prefix + PNG_BASE64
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
    for chunk in chunks:
        assert chunk.metadata.orig_elements == elements
        assert chunk.metadata.orig_elements[0].metadata.image_url is None
        assert source not in str(chunk.to_dict())
    assert elements[0].to_dict() == original
    assert elements[0].metadata.image_url is None
    assert elements[0].metadata.image_base64 is None
