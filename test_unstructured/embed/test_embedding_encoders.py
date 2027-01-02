import pickle

import numpy as np
import pytest

from unstructured.documents.elements import Text
from unstructured.embed.bedrock import BedrockEmbeddingConfig, BedrockEmbeddingEncoder
from unstructured.embed.huggingface import HuggingFaceEmbeddingConfig, HuggingFaceEmbeddingEncoder


@pytest.mark.parametrize(
    ("encoder_cls", "config"),
    [
        (
            BedrockEmbeddingEncoder,
            BedrockEmbeddingConfig(aws_access_key_id="test", aws_secret_access_key="test"),
        ),
        (HuggingFaceEmbeddingEncoder, HuggingFaceEmbeddingConfig()),
    ],
)
def test_embedding_encoder(encoder_cls, config, mocker):
    get_client = mocker.patch.object(type(config), "get_client")
    client = get_client.return_value
    client.embed_query.return_value = [0.6, 0.8]
    client.embed_documents.return_value = [[1.0, 0.0], [0.0, 1.0]]

    encoder = encoder_cls(config=config)
    get_client.assert_not_called()

    np.testing.assert_array_equal(encoder.embed_query("query"), [0.6, 0.8])
    client.embed_query.assert_called_once_with("query")

    elements = encoder.embed_documents([Text("first"), Text("second")])
    client.embed_documents.assert_called_once_with(["first", "second"])
    assert [element.embeddings for element in elements] == [[1.0, 0.0], [0.0, 1.0]]

    assert encoder.num_of_dimensions == (2,)
    assert encoder.is_unit_vector
    client.embed_query.return_value = [3.0, 4.0]
    assert not encoder.is_unit_vector


def test_huggingface_reuses_the_client_until_the_config_changes(mocker):
    get_client = mocker.patch.object(HuggingFaceEmbeddingConfig, "get_client")
    client = get_client.return_value
    client.embed_query.return_value = [1.0, 0.0]
    client.embed_documents.return_value = [[0.0, 1.0]]
    config = HuggingFaceEmbeddingConfig()
    encoder = HuggingFaceEmbeddingEncoder(config)

    encoder.embed_query("query")
    encoder.embed_documents([Text("document")])
    assert encoder.num_of_dimensions == (2,)
    assert encoder.is_unit_vector
    get_client.assert_called_once()

    assert config.encode_kwargs is not None
    config.encode_kwargs["normalize_embeddings"] = True
    encoder.embed_query("again")
    assert get_client.call_count == 2

    # Workers should load their own model, not deserialize the live client.
    restored = pickle.loads(pickle.dumps(encoder))
    assert restored == encoder
    restored.embed_query("worker")
    assert get_client.call_count == 3


def test_huggingface_retries_a_failed_model_change_without_reusing_stale_vectors(mocker):
    first, second = mocker.Mock(), mocker.Mock()
    first.embed_query.return_value = [1.0]
    second.embed_query.return_value = [2.0]
    mocker.patch.object(
        HuggingFaceEmbeddingConfig, "get_client", side_effect=[first, OSError("offline"), second]
    )
    encoder = HuggingFaceEmbeddingEncoder(HuggingFaceEmbeddingConfig(model_name="first"))
    assert encoder.embed_query("query") == [1.0]

    encoder.config.model_name = "second"
    with pytest.raises(OSError, match="offline"):
        encoder.embed_query("query")
    assert encoder.embed_query("query") == [2.0]
