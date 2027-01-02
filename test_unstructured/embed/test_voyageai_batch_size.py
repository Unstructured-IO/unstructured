from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from unstructured.documents.elements import Text
from unstructured.embed.voyageai import (
    MAX_BATCH_SIZE,
    VoyageAIEmbeddingConfig,
    VoyageAIEmbeddingEncoder,
)


@pytest.mark.parametrize(
    ("token_counts", "expected_inputs"),
    [
        ([1, 1, 1, 1], [[["0", "1"], ["2"], ["3"]]]),
        ([32_000, 1, 1, 1], [[["0"]], [["1"], ["2"], ["3"]]]),
    ],
)
def test_contextual_requests_keep_source_documents_separate(mocker, token_counts, expected_inputs):
    client = Mock()
    client.tokenize.return_value = [[1] * count for count in token_counts]
    client.contextualized_embed.side_effect = lambda **kwargs: SimpleNamespace(
        results=[
            SimpleNamespace(embeddings=[[float(text)] for text in group])
            for group in kwargs["inputs"]
        ]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(api_key="unused", model_name="voyage-context-3")
    )
    elements = [Text(str(i)) for i in range(4)]
    for element, directory in zip(elements, ["a", "a", "b", "a"]):
        element.metadata.filename = "report.txt"
        element.metadata.file_directory = directory

    result = encoder.embed_documents(elements)

    assert [call.kwargs["inputs"] for call in client.contextualized_embed.call_args_list] == (
        expected_inputs
    )
    assert [element.embeddings for element in result] == [[0.0], [1.0], [2.0], [3.0]]


@pytest.mark.parametrize("vectors", [[[[1.0], [2.0]]], [[], [[1.0], [2.0]]]])
def test_contextual_response_must_match_each_source_document(mocker, vectors):
    client = Mock()
    client.tokenize.return_value = [[1], [2]]
    client.contextualized_embed.return_value = SimpleNamespace(
        results=[SimpleNamespace(embeddings=group) for group in vectors]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(api_key="unused", model_name="voyage-context-3")
    )
    elements = [Text("one"), Text("two")]
    elements[0].metadata.filename = "first.txt"
    elements[1].metadata.filename = "second.txt"

    with pytest.raises(ValueError, match="input groups"):
        encoder.embed_documents(elements)

    assert all(element.embeddings is None for element in elements)


@pytest.mark.parametrize("batch_size", [1, 2, 4])
def test_document_requests_honor_configured_batch_size(mocker, batch_size):
    client = Mock()
    client.tokenize.return_value = [[1] for _ in range(7)]
    client.embed.side_effect = lambda **kwargs: SimpleNamespace(
        embeddings=[[float(text)] for text in kwargs["texts"]]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(
            api_key="unused", model_name="voyage-3.5", batch_size=batch_size
        )
    )
    elements = [Text(str(index)) for index in range(7)]

    result = encoder.embed_documents(elements)

    batches = [call.kwargs["texts"] for call in client.embed.call_args_list]
    assert [len(batch) for batch in batches] == [
        min(batch_size, len(elements) - start) for start in range(0, len(elements), batch_size)
    ]
    assert [text for batch in batches for text in batch] == [element.text for element in elements]
    assert all(result[index] is element for index, element in enumerate(elements))
    assert [element.embeddings for element in result] == [[float(index)] for index in range(7)]
    client.contextualized_embed.assert_not_called()


@pytest.mark.parametrize(
    ("batch_size", "token_counts", "expected_batch_lengths"),
    [
        pytest.param(1, [1, 1], [2], id="two-chunks-with-size-one"),
        pytest.param(2, [1] * 5, [5], id="small-limit-keeps-neighbors"),
        pytest.param(None, [1, 1], [2], id="default-group-control"),
        pytest.param(1, [16_000, 16_000, 1], [2, 1], id="existing-token-boundary"),
        pytest.param(
            1,
            [1] * (MAX_BATCH_SIZE + 1),
            [MAX_BATCH_SIZE, 1],
            id="existing-chunk-count-boundary",
        ),
    ],
)
def test_contextual_requests_preserve_existing_groups(
    mocker, batch_size, token_counts, expected_batch_lengths
):
    client = Mock()
    client.tokenize.return_value = [[1] * count for count in token_counts]
    client.contextualized_embed.side_effect = lambda **kwargs: SimpleNamespace(
        results=[SimpleNamespace(embeddings=[[float(text)] for text in kwargs["inputs"][0]])]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(
            api_key="unused", model_name="voyage-context-3", batch_size=batch_size
        )
    )
    elements = [Text(str(index)) for index in range(len(token_counts))]
    texts = [element.text for element in elements]

    result = encoder.embed_documents(elements)

    expected_inputs = []
    start = 0
    for length in expected_batch_lengths:
        expected_inputs.append([texts[start : start + length]])
        start += length
    assert [call.kwargs["inputs"] for call in client.contextualized_embed.call_args_list] == (
        expected_inputs
    )
    client.tokenize.assert_called_once_with(texts, model="voyage-context-3")
    client.embed.assert_not_called()
    assert all(result[index] is element for index, element in enumerate(elements))
    assert [element.embeddings for element in result] == [
        [float(index)] for index in range(len(elements))
    ]


@pytest.mark.parametrize("batch_size", [None, MAX_BATCH_SIZE * 2])
def test_default_and_large_batch_sizes_keep_the_existing_provider_cap(batch_size):
    client = Mock()
    texts = [str(index) for index in range(MAX_BATCH_SIZE + 2)]
    client.tokenize.return_value = [[1] for _ in texts]
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(
            api_key="unused", model_name="voyage-3.5", batch_size=batch_size
        )
    )

    batches = list(encoder._build_batches(texts, client))

    assert [len(batch) for batch in batches] == [MAX_BATCH_SIZE, 2]
    assert [text for batch in batches for text in batch] == texts


def test_configured_batch_size_also_respects_the_token_limit(mocker):
    client = Mock()
    client.tokenize.return_value = [[1], [1], [1] * 4, [1], [1]]
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_token_limit", return_value=4)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(api_key="unused", model_name="voyage-3.5", batch_size=2)
    )

    assert list(encoder._build_batches(["a", "b", "c", "d", "e"], client)) == [
        ["a", "b"],
        ["c"],
        ["d", "e"],
    ]


@pytest.mark.parametrize("batch_size", [0, -1])
@pytest.mark.parametrize("model_name", ["voyage-3.5", "voyage-context-3"])
@pytest.mark.parametrize(
    ("token_counts", "expected_batch_lengths"),
    [
        pytest.param([1] * (MAX_BATCH_SIZE + 2), [MAX_BATCH_SIZE, 2], id="count-boundary"),
        pytest.param([16_000, 16_000, 1], [2, 1], id="token-boundary"),
    ],
)
def test_nonpositive_batch_sizes_preserve_default_document_requests(
    mocker, batch_size, model_name, token_counts, expected_batch_lengths
):
    client = Mock()
    client.tokenize.return_value = [[1] * count for count in token_counts]
    client.embed.side_effect = lambda **kwargs: SimpleNamespace(
        embeddings=[[float(text)] for text in kwargs["texts"]]
    )
    client.contextualized_embed.side_effect = lambda **kwargs: SimpleNamespace(
        results=[SimpleNamespace(embeddings=[[float(text)] for text in kwargs["inputs"][0]])]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_token_limit", return_value=32_000)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(
            api_key="unused", model_name=model_name, batch_size=batch_size
        )
    )
    elements = [Text(str(index)) for index in range(len(token_counts))]
    texts = [element.text for element in elements]

    result = encoder.embed_documents(elements)

    expected_batches = []
    start = 0
    for length in expected_batch_lengths:
        expected_batches.append(texts[start : start + length])
        start += length
    if model_name == "voyage-context-3":
        assert [call.kwargs["inputs"] for call in client.contextualized_embed.call_args_list] == (
            [[batch] for batch in expected_batches]
        )
        client.embed.assert_not_called()
    else:
        assert [call.kwargs["texts"] for call in client.embed.call_args_list] == expected_batches
        client.contextualized_embed.assert_not_called()
    client.tokenize.assert_called_once_with(texts, model=model_name)
    assert all(result[index] is element for index, element in enumerate(elements))
    assert [element.embeddings for element in result] == [
        [float(index)] for index in range(len(elements))
    ]


@pytest.mark.parametrize("batch_size", [0, -1])
@pytest.mark.parametrize("model_name", ["voyage-3.5", "voyage-context-3"])
def test_nonpositive_batch_sizes_preserve_query_requests(mocker, batch_size, model_name):
    client = Mock()
    client.embed.return_value = SimpleNamespace(embeddings=[[1.0, 2.0]])
    client.contextualized_embed.return_value = SimpleNamespace(
        results=[SimpleNamespace(embeddings=[[1.0, 2.0]])]
    )
    mocker.patch.object(VoyageAIEmbeddingConfig, "get_client", return_value=client)
    encoder = VoyageAIEmbeddingEncoder(
        config=VoyageAIEmbeddingConfig(
            api_key="unused", model_name=model_name, batch_size=batch_size
        )
    )

    assert encoder.embed_query("query") == [1.0, 2.0]

    if model_name == "voyage-context-3":
        client.contextualized_embed.assert_called_once_with(
            inputs=[["query"]], model=model_name, input_type="query", output_dimension=None
        )
        client.embed.assert_not_called()
    else:
        client.embed.assert_called_once_with(
            texts=["query"],
            model=model_name,
            input_type="query",
            truncation=None,
            output_dimension=None,
        )
        client.contextualized_embed.assert_not_called()
    client.tokenize.assert_not_called()
