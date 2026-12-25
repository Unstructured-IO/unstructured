"""Test suite for the `unstructured.file_utils.ndjson` module."""

from __future__ import annotations

import json

import pytest

from unstructured.file_utils import ndjson

# -- JSON allows these unescaped inside a string, and `str.splitlines()` splits on them --
_UNICODE_LINE_SEPARATORS = [chr(0x85), chr(0x2028), chr(0x2029)]


@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def it_loads_a_record_whole_when_a_string_in_it_holds_a_Unicode_line_separator(separator: str):
    records = [{"key": f"a{separator}b"}, {"key": "c"}]

    assert ndjson.loads(ndjson.dumps(records, ensure_ascii=False)) == records


@pytest.mark.parametrize("separator", _UNICODE_LINE_SEPARATORS)
def and_it_loads_records_that_only_a_Unicode_line_separator_delimits(separator: str):
    assert ndjson.loads(f'{{"key": "a"}}{separator}{{"key": "b"}}{separator}') == [
        {"key": "a"},
        {"key": "b"},
    ]


@pytest.mark.parametrize("s", ['{"key": "a"}\n{"key": ', '{"key": "a"}\n\n{"key": "b"}'])
def but_it_raises_on_a_line_that_is_not_JSON(s: str):
    with pytest.raises(json.JSONDecodeError):
        ndjson.loads(s)
