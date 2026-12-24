"""Source timestamps survive serialized-element rehydration unless overridden."""

import io

import pytest

from unstructured.documents.elements import ElementMetadata, Text
from unstructured.partition.ndjson import partition_ndjson
from unstructured.staging.base import elements_to_ndjson


@pytest.mark.parametrize("override", [None, "2026-01-02T03:04:05"])
@pytest.mark.parametrize("use_stream", [False, True])
def test_rehydrated_elements_retain_individual_timestamps_unless_overridden(override, use_stream):
    source_times = ["2001-02-03T04:05:06", None, "2012-10-09T08:07:06"]
    originals = [
        Text(f"Paragraph {i}", metadata=ElementMetadata(last_modified=value))
        for i, value in enumerate(source_times)
    ]
    serialized = elements_to_ndjson(originals)
    if use_stream:
        restored = partition_ndjson(
            file=io.BytesIO(serialized.encode()), metadata_last_modified=override
        )
    else:
        restored = partition_ndjson(text=serialized, metadata_last_modified=override)
    assert [element.text for element in restored] == [element.text for element in originals]
    assert [element.metadata.last_modified for element in restored] == [
        override or value for value in source_times
    ]


def test_arbitrary_ndjson_accepts_explicit_timestamp():
    timestamp = "2026-01-02T03:04:05"
    result = partition_ndjson(text='{"customer": "value"}', metadata_last_modified=timestamp)
    assert result[0].metadata.last_modified == timestamp
