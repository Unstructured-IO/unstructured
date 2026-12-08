"""Minimal OpenAI-compatible client for a LiteLLM proxy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import requests

DEFAULT_LITELLM_BASE_URL = "https://llmgateway.unitalk.ai/v1"


class LiteLLMError(RuntimeError):
    """A gateway request failed or returned an invalid response."""


@dataclass(frozen=True)
class LiteLLMConfig:
    """Per-call gateway settings. ``base_url`` must include the API prefix, normally ``/v1``."""

    api_key: str = field(repr=False)
    base_url: str = DEFAULT_LITELLM_BASE_URL
    timeout: float = 60.0

    def __post_init__(self) -> None:
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise ValueError("A non-empty LiteLLM API key is required.")
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "LiteLLM base_url must be an HTTP(S) URL without credentials or query."
            )
        if self.timeout <= 0:
            raise ValueError("LiteLLM timeout must be positive.")


class LiteLLMClient:
    """Send requests using only the key supplied in the configuration."""

    def __init__(self, config: LiteLLMConfig) -> None:
        self._config = config

    def post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if endpoint not in ("embeddings", "chat/completions"):
            raise ValueError("Unsupported LiteLLM endpoint.")
        try:
            response = requests.post(
                f"{self._config.base_url.rstrip('/')}/{endpoint}",
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                json=payload,
                timeout=self._config.timeout,
                allow_redirects=False,
            )
        except requests.RequestException:
            # Do not expose request details, headers, or document data in exception messages.
            raise LiteLLMError("LiteLLM request failed.") from None

        if not 200 <= response.status_code < 300:
            raise LiteLLMError(f"LiteLLM request failed with HTTP {response.status_code}.")
        try:
            result = response.json()
        except ValueError:
            raise LiteLLMError("LiteLLM returned invalid JSON.") from None
        if not isinstance(result, dict):
            raise LiteLLMError("LiteLLM returned an invalid response.")
        return result
