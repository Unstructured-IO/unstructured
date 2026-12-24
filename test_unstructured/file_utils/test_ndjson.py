"""Test-suite for `unstructured.file_utils.ndjson` module."""

import io

from unstructured.file_utils import ndjson


def test_loads_keeps_a_string_holding_a_unicode_line_separator():
    assert ndjson.loads('{"note": "one two"}\n{"n": 2}\n') == [
        {"note": "one two"},
        {"n": 2},
    ]


def test_loads_reads_CRLF_line_endings():
    assert ndjson.loads('{"a": 1}\r\n{"b": 2}\r\n') == [{"a": 1}, {"b": 2}]


def test_load_reads_a_binary_file():
    assert ndjson.load(io.BytesIO(b'{"a": 1}\n{"b": 2}\n')) == [{"a": 1}, {"b": 2}]
