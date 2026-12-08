"""Embedding encoder for a LiteLLM proxy."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from pydantic import SecretStr

from unstructured.documents.elements import Element
from unstructured.embed.interfaces import BaseEmbeddingEncoder, EmbeddingConfig
from unstructured.gateway.litellm import (
    DEFAULT_LITELLM_BASE_URL,
    LiteLLMClient,
    LiteLLMConfig,
    LiteLLMError,
)


class LiteLLMEmbeddingConfig(EmbeddingConfig):
    api_key: SecretStr
    model_name: str
    base_url: str = DEFAULT_LITELLM_BASE_URL
    timeout: float = 60.0

    def get_client(self) -> LiteLLMClient:
        return LiteLLMClient(
            LiteLLMConfig(
                api_key=self.api_key.get_secret_value(),
                base_url=self.base_url,
                timeout=self.timeout,
            )
        )


@dataclass
class LiteLLMEmbeddingEncoder(BaseEmbeddingEncoder):
    config: LiteLLMEmbeddingConfig

    def initialize(self) -> None:
        self.config.get_client()
        if not self.config.model_name.strip():
            raise ValueError("A LiteLLM embedding model name is required.")

    @property
    def num_of_dimensions(self) -> tuple[int, ...]:
        return np.shape(self.embed_query("Q"))

    @property
    def is_unit_vector(self) -> bool:
        return bool(np.isclose(np.linalg.norm(self.embed_query("Q")), 1.0))

    def _embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if not self.config.model_name.strip():
            raise ValueError("A LiteLLM embedding model name is required.")
        result = self.config.get_client().post(
            "embeddings", {"model": self.config.model_name, "input": texts}
        )
        data = result.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise LiteLLMError("LiteLLM returned an invalid embedding response.")
        vectors: dict[int, list[float]] = {}
        for item in data:
            if not isinstance(item, dict):
                raise LiteLLMError("LiteLLM returned an invalid embedding response.")
            index, vector = item.get("index"), item.get("embedding")
            if (
                type(index) is not int
                or index not in range(len(texts))
                or index in vectors
                or not isinstance(vector, list)
                or not vector
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in vector
                )
            ):
                raise LiteLLMError("LiteLLM returned an invalid embedding response.")
            vectors[index] = vector
        if len({len(vector) for vector in vectors.values()}) != 1:
            raise LiteLLMError("LiteLLM returned embeddings with inconsistent dimensions.")
        return [vectors[index] for index in range(len(texts))]

    def embed_query(self, query: str) -> list[float]:
        return self._embed([str(query)])[0]

    def embed_documents(self, elements: list[Element]) -> list[Element]:
        embeddings = self._embed([str(element) for element in elements])
        for element, embedding in zip(elements, embeddings):
            element.embeddings = embedding
        return elements
