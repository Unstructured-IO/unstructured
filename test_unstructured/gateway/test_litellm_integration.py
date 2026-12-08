"""Exercise both clients over HTTP without contacting a real gateway."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

from unstructured.documents.elements import ElementMetadata, Table, Text
from unstructured.embed.litellm import LiteLLMEmbeddingConfig, LiteLLMEmbeddingEncoder
from unstructured.file_utils.model import FileType
from unstructured.partition.litellm import partition_via_litellm


def test_embedding_and_vision_forward_the_caller_key(monkeypatch):
    import unstructured.partition.litellm as module

    requests_seen = []

    class GatewayHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests_seen.append((self.path, self.headers.get("Authorization"), body))
            if self.path == "/v1/chat/completions":
                output = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {"table_html": "<table><tr><td>Revenue</td></tr></table>"}
                                )
                            },
                        }
                    ]
                }
            else:
                output = {"data": [{"index": 0, "embedding": [0.25, 0.75]}]}
            encoded = json.dumps(output).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        encoder = LiteLLMEmbeddingEncoder(
            config=LiteLLMEmbeddingConfig(api_key="caller-key", model_name="embed", base_url=url)
        )
        assert encoder.embed_query("query") == [0.25, 0.75]
        other_encoder = LiteLLMEmbeddingEncoder(
            config=LiteLLMEmbeddingConfig(api_key="other-key", model_name="embed", base_url=url)
        )
        assert other_encoder.embed_query("other query") == [0.25, 0.75]
        monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
        monkeypatch.setattr(module, "dependency_exists", lambda name: True)
        monkeypatch.setattr(
            module,
            "partition",
            Mock(
                return_value=[
                    Text("local"),
                    Table(
                        "old",
                        metadata=ElementMetadata(
                            image_base64="dGFibGU=", image_mime_type="image/jpeg", page_number=3
                        ),
                    ),
                ]
            ),
        )
        elements = partition_via_litellm(
            filename="test.pdf", api_key="caller-key", model_name="vision", base_url=url
        )
        assert elements[1].text == "Revenue"
        assert elements[1].metadata.page_number == 3
        assert [r[0] for r in requests_seen] == [
            "/v1/embeddings",
            "/v1/embeddings",
            "/v1/chat/completions",
        ]
        assert [r[1] for r in requests_seen] == [
            "Bearer caller-key",
            "Bearer other-key",
            "Bearer caller-key",
        ]
        assert [r[2]["model"] for r in requests_seen] == ["embed", "embed", "vision"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
