from unstructured.documents.elements import Text
from unstructured.embed.vertexai import VertexAIEmbeddingConfig, VertexAIEmbeddingEncoder


def test_embed_documents_does_not_break_element_to_dict(mocker):
    # Mocked client with the desired behavior for embed_documents
    mock_client = mocker.MagicMock()
    mock_client.embed_documents.side_effect = lambda texts: [1 for _ in texts]

    # Mock create_client to return our mock_client
    mocker.patch.object(VertexAIEmbeddingConfig, "get_client", return_value=mock_client)

    encoder = VertexAIEmbeddingEncoder(config=VertexAIEmbeddingConfig(api_key="api_key"))
    elements = encoder.embed_documents(
        elements=[Text("This is sentence 1"), Text("This is sentence 2")],
    )
    assert len(elements) == 2
    assert elements[0].to_dict()["text"] == "This is sentence 1"
    assert elements[1].to_dict()["text"] == "This is sentence 2"


def test_default_model_is_not_the_retired_gecko():
    # textembedding-gecko@001 was retired by Google (2025-04-21) and now fails on every call.
    config = VertexAIEmbeddingConfig(api_key="api_key")
    assert config.model_name == "gemini-embedding-001"


def test_default_model_gets_one_text_per_request(mocker):
    # Vertex AI accepts a single input text per request for gemini-embedding-001.
    mock_client = mocker.MagicMock()
    mock_client.embed_documents.side_effect = lambda texts: [[float(len(t))] for t in texts]
    mocker.patch.object(VertexAIEmbeddingConfig, "get_client", return_value=mock_client)
    encoder = VertexAIEmbeddingEncoder(config=VertexAIEmbeddingConfig(api_key="api_key"))

    elements = encoder.embed_documents(elements=[Text("one"), Text("three")])

    assert [c.args[0] for c in mock_client.embed_documents.call_args_list] == [["one"], ["three"]]
    assert [e.embeddings for e in elements] == [[3.0], [5.0]]


def test_other_models_keep_batched_requests(mocker):
    mock_client = mocker.MagicMock()
    mock_client.embed_documents.return_value = [[1.0], [2.0]]
    mocker.patch.object(VertexAIEmbeddingConfig, "get_client", return_value=mock_client)
    encoder = VertexAIEmbeddingEncoder(
        config=VertexAIEmbeddingConfig(api_key="api_key", model_name="text-embedding-005")
    )

    encoder.embed_documents(elements=[Text("one"), Text("three")])

    mock_client.embed_documents.assert_called_once_with(["one", "three"])
