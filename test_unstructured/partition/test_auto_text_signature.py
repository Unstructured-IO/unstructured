"""Auto-partitioning must retain text that happens to start with a PDF marker."""

import io

import pytest

from unstructured.partition.auto import partition


@pytest.mark.parametrize("text", ["%PDF-1.7", "%PDF-1.7 is how a PDF starts."])
def test_auto_partition_preserves_plain_text_with_pdf_marker(text: str):
    elements = partition(file=io.BytesIO(text.encode()), content_type="text/plain")

    assert [element.text for element in elements] == [text]
    assert all(element.metadata.filetype == "text/plain" for element in elements)
