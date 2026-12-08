from unittest.mock import Mock

import pytest

from unstructured.documents.elements import Text
from unstructured.embed.litellm import LiteLLMEmbeddingConfig, LiteLLMEmbeddingEncoder
from unstructured.gateway.litellm import LiteLLMClient, LiteLLMError


def test_embeddings_preserve_input_order_and_use_model_and_key(monkeypatch):
    post = Mock(
        return_value={
            "data": [
                {"index": 1, "embedding": [3.0, 4.0]},
                {"index": 0, "embedding": [1.0, 2.0]},
            ]
        }
    )
    monkeypatch.setattr(LiteLLMClient, "post", post)
    config = LiteLLMEmbeddingConfig(api_key="key", model_name="company-embedding")
    encoder = LiteLLMEmbeddingEncoder(config=config)
    elements = [Text("first"), Text("second")]

    assert encoder.embed_documents(elements) == elements
    assert [element.embeddings for element in elements] == [[1.0, 2.0], [3.0, 4.0]]
    post.assert_called_once_with(
        "embeddings", {"model": "company-embedding", "input": ["first", "second"]}
    )
    assert config.get_client()._config.api_key == "key"
    assert "key" not in str(config.api_key)


def test_empty_documents_do_not_call_gateway(monkeypatch):
    post = Mock()
    monkeypatch.setattr(LiteLLMClient, "post", post)
    encoder = LiteLLMEmbeddingEncoder(
        config=LiteLLMEmbeddingConfig(api_key="key", model_name="embedding")
    )
    assert encoder.embed_documents([]) == []
    post.assert_not_called()


@pytest.mark.parametrize(
    "data",
    [
        [],
        [{"index": 0, "embedding": []}],
        [{"index": 1, "embedding": [1.0]}],
        [{"index": 0, "embedding": [float("nan")]}],
        [{"index": 0, "embedding": [True]}],
    ],
)
def test_rejects_invalid_embeddings(monkeypatch, data):
    monkeypatch.setattr(LiteLLMClient, "post", Mock(return_value={"data": data}))
    encoder = LiteLLMEmbeddingEncoder(
        config=LiteLLMEmbeddingConfig(api_key="key", model_name="embedding")
    )
    with pytest.raises(LiteLLMError):
        encoder.embed_query("query")
