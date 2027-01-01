# type: ignore
import json
import os
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, List, Optional

import numpy as np
from pydantic import Field, SecretStr

from unstructured.documents.elements import (
    Element,
)
from unstructured.embed.interfaces import BaseEmbeddingEncoder, EmbeddingConfig
from unstructured.utils import FileHandler, requires_dependencies

if TYPE_CHECKING:
    from langchain_google_vertexai import VertexAIEmbeddings


class VertexAIEmbeddingConfig(EmbeddingConfig):
    api_key: SecretStr
    model_name: Optional[str] = Field(default="gemini-embedding-001")

    def register_application_credentials(self):
        """Point `GOOGLE_APPLICATION_CREDENTIALS` at a key file that only the current user can read.

        `get_client()` does not need this, only code that relies on that environment variable. The
        file is not deleted when the process exits.
        """
        application_credentials_path = os.path.join("/tmp", "google-vertex-app-credentials.json")
        # -- `mkstemp()` creates a file with mode 0600. Moving it into place, instead of writing to
        # -- the path, also replaces a key that an older version left there for everyone to read --
        file_descriptor, private_path = tempfile.mkstemp(
            dir=os.path.dirname(application_credentials_path)
        )
        os.close(file_descriptor)
        credentials_file = FileHandler(private_path)
        try:
            credentials_file.write_file(json.dumps(json.loads(self.api_key.get_secret_value())))
            os.replace(private_path, application_credentials_path)
        finally:
            credentials_file.cleanup_file()
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = application_credentials_path

    @requires_dependencies(
        ["langchain", "langchain_google_vertexai"],
        extras="embed-vertexai",
    )
    def get_client(self) -> "VertexAIEmbeddings":
        """Creates a Langchain VertexAI python client to embed elements."""
        from google.oauth2 import service_account
        from langchain_google_vertexai import VertexAIEmbeddings

        credentials = service_account.Credentials.from_service_account_info(
            json.loads(self.api_key.get_secret_value())
        )
        vertexai_client = VertexAIEmbeddings(
            model_name=self.model_name, credentials=credentials, project=credentials.project_id
        )
        return vertexai_client


@dataclass
class VertexAIEmbeddingEncoder(BaseEmbeddingEncoder):
    config: VertexAIEmbeddingConfig

    def get_exemplary_embedding(self) -> List[float]:
        return self.embed_query(query="A sample query.")

    def initialize(self):
        pass

    @property
    def num_of_dimensions(self):
        exemplary_embedding = self.get_exemplary_embedding()
        return np.shape(exemplary_embedding)

    @property
    def is_unit_vector(self):
        exemplary_embedding = self.get_exemplary_embedding()
        return np.isclose(np.linalg.norm(exemplary_embedding), 1.0)

    def embed_query(self, query):
        client = self.config.get_client()
        result = client.embed_query(str(query))
        return result

    def embed_documents(self, elements: List[Element]) -> List[Element]:
        client = self.config.get_client()
        texts = [str(e) for e in elements]
        if self.config.model_name == "gemini-embedding-001":
            # Vertex AI accepts a single input text per request for this model.
            embeddings = [vector for text in texts for vector in client.embed_documents([text])]
        else:
            embeddings = client.embed_documents(texts)
        elements_with_embeddings = self._add_embeddings_to_elements(elements, embeddings)
        return elements_with_embeddings

    def _add_embeddings_to_elements(self, elements, embeddings) -> List[Element]:
        assert len(elements) == len(embeddings)
        for element, embedding in zip(elements, embeddings):
            element.embeddings = embedding
        return elements
