from unittest.mock import Mock

import pytest
import requests

from unstructured.gateway.litellm import LiteLLMClient, LiteLLMConfig, LiteLLMError


def test_forwards_key_and_disables_redirects(monkeypatch):
    post = Mock(return_value=Mock(status_code=200, json=Mock(return_value={"data": []})))
    monkeypatch.setattr(requests, "post", post)
    config = LiteLLMConfig(api_key="caller-secret", base_url="https://gateway.test/v1/", timeout=9)

    assert LiteLLMClient(config).post("embeddings", {"input": ["hello"]}) == {"data": []}
    post.assert_called_once_with(
        "https://gateway.test/v1/embeddings",
        headers={"Authorization": "Bearer caller-secret"},
        json={"input": ["hello"]},
        timeout=9,
        allow_redirects=False,
    )
    assert "caller-secret" not in repr(config)


@pytest.mark.parametrize("status", [301, 401, 500])
def test_http_errors_do_not_expose_response_or_key(monkeypatch, status):
    post = Mock(return_value=Mock(status_code=status, text="caller-secret"))
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(LiteLLMError) as exc:
        LiteLLMClient(LiteLLMConfig(api_key="caller-secret")).post("embeddings", {})
    assert str(status) in str(exc.value)
    assert "caller-secret" not in str(exc.value)


def test_network_errors_do_not_expose_request_details(monkeypatch):
    monkeypatch.setattr(
        requests, "post", Mock(side_effect=requests.RequestException("caller-secret"))
    )
    with pytest.raises(LiteLLMError, match="LiteLLM request failed") as exc:
        LiteLLMClient(LiteLLMConfig(api_key="caller-secret")).post("embeddings", {})
    assert "caller-secret" not in str(exc.value)


@pytest.mark.parametrize(
    "url",
    ["https://user:secret@gateway.test/v1", "https://gateway.test/v1?key=secret", "ftp://test"],
)
def test_rejects_invalid_base_url(url):
    with pytest.raises(ValueError):
        LiteLLMConfig(api_key="key", base_url=url)


def test_invalid_json(monkeypatch):
    response = Mock(status_code=200)
    response.json.side_effect = ValueError("bad JSON")
    monkeypatch.setattr(requests, "post", Mock(return_value=response))
    with pytest.raises(LiteLLMError, match="invalid JSON"):
        LiteLLMClient(LiteLLMConfig(api_key="key")).post("embeddings", {})
