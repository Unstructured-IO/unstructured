import json
from unittest.mock import Mock

import pytest

from unstructured.documents.elements import ElementMetadata, Image, Table, Text
from unstructured.file_utils.model import FileType
from unstructured.gateway.litellm import LiteLLMClient, LiteLLMError
from unstructured.partition.litellm import partition_via_litellm


@pytest.fixture(autouse=True)
def hi_res_available(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "dependency_exists", lambda name: True)


def vision_response(data, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason, "message": {"content": json.dumps(data)}}]}


def test_partition_enriches_selected_regions_and_preserves_metadata(monkeypatch):
    import unstructured.partition.litellm as module

    original = [
        Text("local text"),
        Image(
            "old image text",
            metadata=ElementMetadata(
                page_number=1, image_base64="aW1hZ2U=", image_mime_type="image/jpeg"
            ),
        ),
        Table(
            "old table text",
            metadata=ElementMetadata(
                page_number=2, image_base64="dGFibGU=", image_mime_type="image/jpeg"
            ),
        ),
    ]
    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    local_partition = Mock(return_value=original)
    monkeypatch.setattr(module, "partition", local_partition)
    calls = []

    def post(client, endpoint, payload):
        calls.append((client._config, endpoint, payload))
        if len(calls) == 1:
            return vision_response({"text": "image text"})
        return vision_response(
            {"table_html": '<table><tr><td onclick="bad()">A</td><td>B</td></tr></table>'}
        )

    monkeypatch.setattr(LiteLLMClient, "post", post)
    result = partition_via_litellm(
        filename="document.pdf",
        api_key="caller-key",
        model_name="company-vision",
        base_url="https://gateway.test/v1",
    )

    assert [e.text for e in result] == ["local text", "image text", "A B"]
    assert result[2].metadata.page_number == 2
    assert result[2].metadata.table_extraction_method == "vlm"
    assert "onclick" not in result[2].metadata.text_as_html
    assert result[1].metadata.image_base64 is None
    assert result[2].metadata.image_base64 is None
    assert original[1].text == "old image text"
    assert original[2].text == "old table text"
    assert all(call[0].api_key == "caller-key" for call in calls)
    assert all(call[1] == "chat/completions" for call in calls)
    assert calls[0][2]["model"] == "company-vision"
    assert calls[0][2]["messages"][0]["content"][1]["image_url"]["url"] == (
        "data:image/jpeg;base64,aW1hZ2U="
    )
    assert local_partition.call_args.kwargs["strategy"] == "hi_res"
    assert local_partition.call_args.kwargs["extract_image_block_types"] == ["Image", "Table"]
    assert "api_key" not in local_partition.call_args.kwargs


def test_retains_crops_only_when_requested(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PNG))
    monkeypatch.setattr(
        module,
        "partition",
        Mock(
            return_value=[
                Image("", metadata=ElementMetadata(image_base64="abc", image_mime_type="image/png"))
            ]
        ),
    )
    monkeypatch.setattr(LiteLLMClient, "post", Mock(return_value=vision_response({"text": ""})))
    result = partition_via_litellm(
        filename="image.png", api_key="key", model_name="vision", include_image_payload=True
    )
    assert result[0].metadata.image_base64 == "abc"


def test_missing_crop_is_an_error(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[Table("table")]))
    with pytest.raises(LiteLLMError, match="no image crop"):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")


def test_no_detected_regions_needs_no_gateway_request(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[Text("local text")]))
    post = Mock()
    monkeypatch.setattr(LiteLLMClient, "post", post)
    elements = partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")
    assert elements[0].text == "local text"
    post.assert_not_called()


def test_missing_hi_res_does_not_silently_fallback(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "dependency_exists", lambda name: False)
    with pytest.raises(ImportError, match="hi_res"):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")


@pytest.mark.parametrize(
    "response",
    [
        {"choices": []},
        {"choices": [None]},
        vision_response({"table_html": "<p>not a table</p>"}),
        vision_response({"table_html": "<table><tr><td>x</td></tr></table>"}, "length"),
    ],
)
def test_invalid_vision_response_fails_without_mutating_local_elements(monkeypatch, response):
    import unstructured.partition.litellm as module

    table = Table(
        "original", metadata=ElementMetadata(image_base64="abc", image_mime_type="image/png")
    )
    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[table]))
    monkeypatch.setattr(LiteLLMClient, "post", Mock(return_value=response))
    with pytest.raises(LiteLLMError):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")
    assert table.text == "original"
    assert table.metadata.text_as_html is None


def test_rejects_unsupported_format_and_chunking(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.TXT))
    with pytest.raises(ValueError, match="PDF and image"):
        partition_via_litellm(filename="file.txt", api_key="key", model_name="vision")
    with pytest.raises(ValueError, match="controls"):
        partition_via_litellm(
            filename="file.pdf", api_key="key", model_name="vision", chunking_strategy="basic"
        )


def test_real_auto_partition_routes_pdf_before_enrichment(monkeypatch):
    from unstructured.partition import auto

    local_partition = Mock(
        return_value=[
            Table(
                "local",
                metadata=ElementMetadata(
                    image_base64="abc", image_mime_type="image/jpeg", page_number=1
                ),
            )
        ]
    )
    monkeypatch.setattr(auto._PartitionerLoader, "get", lambda self, file_type: local_partition)
    monkeypatch.setattr(
        LiteLLMClient,
        "post",
        Mock(return_value=vision_response({"table_html": "<table><tr><td>ok</td></tr></table>"})),
    )
    elements = partition_via_litellm(
        filename="example-docs/pdf/loremipsum-flat.pdf",
        api_key="key",
        model_name="vision",
        element_types=("Table",),
    )
    assert elements[0].text == "ok"
    assert elements[0].metadata.filetype == "application/pdf"
    assert local_partition.call_args.kwargs["strategy"] == "hi_res"
    assert local_partition.call_args.kwargs["extract_image_block_to_payload"] is True
