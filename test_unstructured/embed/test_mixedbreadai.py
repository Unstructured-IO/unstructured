from types import SimpleNamespace

import pytest

from unstructured.documents.elements import Text
from unstructured.embed.mixedbreadai import (
    MixedbreadAIEmbeddingConfig,
    MixedbreadAIEmbeddingEncoder,
)


def test_embed_documents_does_not_break_element_to_dict(mocker):
    mock_client = mocker.MagicMock()

    def mock_embeddings(
        model,
        normalized,
        encoding_format,
        truncation_strategy,
        request_options,
        input,
    ):
        mock_response = mocker.MagicMock()
        mock_response.data = [
            mocker.MagicMock(index=i, embedding=[i, i + 1]) for i in range(len(input))
        ]
        return mock_response

    mock_client.embeddings.side_effect = mock_embeddings

    # Mock get_client to return our mock_client
    mocker.patch.object(MixedbreadAIEmbeddingConfig, "get_client", return_value=mock_client)

    encoder = MixedbreadAIEmbeddingEncoder(
        config=MixedbreadAIEmbeddingConfig(
            api_key="api_key", model_name="mixedbread-ai/mxbai-embed-large-v1"
        )
    )

    elements = encoder.embed_documents(
        elements=[Text("This is sentence 1"), Text("This is sentence 2")],
    )
    assert len(elements) == 2
    assert elements[0].to_dict()["text"] == "This is sentence 1"
    assert elements[1].to_dict()["text"] == "This is sentence 2"
    assert elements[0].embeddings is not None
    assert elements[1].embeddings is not None


def _encoder_with_batches(mocker, *batches):
    client = mocker.Mock()
    client.embeddings.side_effect = [
        SimpleNamespace(
            data=[SimpleNamespace(index=i, embedding=[value]) for i, value in batch]
        )
        for batch in batches
    ]
    mocker.patch.object(MixedbreadAIEmbeddingConfig, "get_client", return_value=client)
    return MixedbreadAIEmbeddingEncoder(MixedbreadAIEmbeddingConfig(api_key="test"))


def test_embed_documents_orders_indices_within_each_batch(mocker):
    elements = [Text(str(i)) for i in range(129)]
    first = [(i, i + 0.5) for i in reversed(range(128))]
    _encoder_with_batches(mocker, first, [(0, 128.5)]).embed_documents(elements)
    assert [element.embeddings for element in elements] == [[i + 0.5] for i in range(129)]


@pytest.mark.parametrize("indices", [[0, 0], [-1, 0], [0, 2], [0], [0, 1, 2]])
def test_embed_documents_rejects_invalid_indices_before_assignment(mocker, indices):
    elements = [Text("first"), Text("second")]
    encoder = _encoder_with_batches(mocker, [(i, i + 0.5) for i in indices])
    with pytest.raises(ValueError, match="response indices"):
        encoder.embed_documents(elements)
    assert all(element.embeddings is None for element in elements)
