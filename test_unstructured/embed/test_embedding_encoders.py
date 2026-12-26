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
