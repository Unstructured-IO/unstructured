"""Test-suite for `unstructured.partition.common.json_partitioning` module."""

from __future__ import annotations

import codecs
import io
import json

import pytest

from unstructured.documents.elements import CheckBox
from unstructured.partition.common.json_partitioning import (
    is_element_shaped_dict,
    loads_strict_json,
    pretty_json_text,
    read_json_text,
)
from unstructured.partition.json import partition_json
from unstructured.partition.ndjson import partition_ndjson


def test_partition_json_reads_a_utf8_bom_with_an_explicit_encoding(tmp_path):
    path = tmp_path / "records.json"
    path.write_bytes('{"name":"a\ufeffb"}'.encode("utf-8-sig"))

    (element,) = partition_json(filename=str(path), encoding="utf-8")

    assert json.loads(element.text) == {"name": "a\ufeffb"}


def test_partition_ndjson_reads_a_utf8_bom_with_an_encoding_alias():
    stream = io.BytesIO(codecs.BOM_UTF8 + b'{"id":1}\n{"id":2}\n')

    elements = partition_ndjson(file=stream, encoding="UTF_8")

    assert [json.loads(e.text) for e in elements] == [{"id": 1}, {"id": 2}]


@pytest.mark.parametrize("encoding", ["utf8", "utf-8-sig"])
def test_read_json_text_drops_only_one_utf8_bom(encoding):
    stream = io.BytesIO(codecs.BOM_UTF8 * 2 + b"{}")

    assert read_json_text(file=stream, encoding=encoding) == "\ufeff{}"


def test_read_json_text_leaves_the_bom_to_other_codecs():
    stream = io.BytesIO("\ufeff{}".encode("utf-16-le"))

    assert read_json_text(file=stream, encoding="utf-16-le") == "\ufeff{}"


def test_read_json_text_keeps_the_original_byte_offset_on_invalid_utf8():
    data = codecs.BOM_UTF8 + b'{"name":"\xff"}'

    with pytest.raises(UnicodeDecodeError) as exc:
        read_json_text(file=io.BytesIO(data), encoding="utf-8")

    assert exc.value.object == data
    assert exc.value.start == data.index(b"\xff")


# ================================================================================================
# Describe `is_element_shaped_dict()`
# ================================================================================================


def it_affirms_a_recognized_text_type_with_a_str_text_field():
    assert is_element_shaped_dict({"type": "Title", "text": "x"}) is True


def it_affirms_a_CheckBox_with_a_bool_checked_field():
    assert is_element_shaped_dict({"type": "CheckBox", "checked": True}) is True


def but_it_rejects_a_CheckBox_with_no_checked_field():
    assert is_element_shaped_dict({"type": "CheckBox"}) is False


def and_it_rejects_a_CheckBox_with_a_non_bool_checked_field():
    assert is_element_shaped_dict({"type": "CheckBox", "checked": "yes"}) is False


def it_affirms_a_TableChunk_with_a_str_text_field():
    assert is_element_shaped_dict({"type": "TableChunk", "text": "x"}) is True


def but_it_rejects_a_TableChunk_with_no_text_field():
    assert is_element_shaped_dict({"type": "TableChunk"}) is False


def and_it_rejects_a_TableChunk_with_a_non_str_text_field():
    assert is_element_shaped_dict({"type": "TableChunk", "text": 42}) is False


def it_affirms_an_element_shaped_dict_with_an_explicit_None_metadata():
    assert is_element_shaped_dict({"type": "Title", "text": "x", "metadata": None}) is True


def but_it_rejects_a_dict_with_a_non_dict_metadata():
    assert is_element_shaped_dict({"type": "Title", "text": "x", "metadata": "weird"}) is False


def it_rejects_a_dict_with_an_unrecognized_type():
    # -- a recognizable "text" field is not enough; the type vocabulary is closed --
    assert is_element_shaped_dict({"type": "Widget", "text": "x"}) is False


def it_rejects_a_dict_with_a_non_str_type():
    assert is_element_shaped_dict({"type": 42, "text": "x"}) is False


def and_it_rejects_a_dict_with_an_unhashable_type_without_crashing():
    assert is_element_shaped_dict({"type": ["Title"], "text": "x"}) is False


def it_rejects_a_non_dict_value():
    assert is_element_shaped_dict(["not", "a", "dict"]) is False


# ================================================================================================
# CheckBox round-trip
# ================================================================================================


def it_rehydrates_a_CheckBox_through_partition_json():
    elements = partition_json(text='[{"type": "CheckBox", "checked": true}]')

    assert len(elements) == 1
    assert isinstance(elements[0], CheckBox)
    assert elements[0].checked is True


# ================================================================================================
# Describe `loads_strict_json()`
# ================================================================================================


def it_parses_valid_json_like_json_loads():
    assert loads_strict_json('{"a": 1, "b": [2, 3.5, "x"]}') == {"a": 1, "b": [2, 3.5, "x"]}


@pytest.mark.parametrize("payload", ["NaN", "Infinity", "-Infinity", '{"x": NaN}', "[Infinity]"])
def it_rejects_non_standard_json_constants(payload: str):
    # -- json.loads accepts these by default; loads_strict_json must reject them as malformed --
    with pytest.raises(json.JSONDecodeError):
        loads_strict_json(payload)


@pytest.mark.parametrize("control_type", [None, "checkbox", "radio", "switch", False, []])
def test_checkbox_shape_checks_control_type(control_type):
    row = {"type": "CheckBox", "checked": True, "control_type": control_type}
    assert is_element_shaped_dict(row) is (control_type in (None, "checkbox", "radio"))


# ================================================================================================
# Describe `pretty_json_text()`
# ================================================================================================


def it_writes_non_ASCII_characters_as_themselves_rather_than_as_escapes():
    value = {"title": "東京の天気", "city": "São Paulo", "mood": "🙂"}

    assert pretty_json_text(value) == (
        '{\n  "city": "São Paulo",\n  "mood": "🙂",\n  "title": "東京の天気"\n}'
    )


def but_it_keeps_a_lone_surrogate_escaped_so_the_text_can_be_encoded_as_UTF_8():
    # -- a JSON escape can hold one half of a surrogate pair on its own; UTF-8 cannot encode that
    # -- character, and element ids are hashed from the UTF-8 bytes of the text --
    value = {"city": "São Paulo", "key": chr(0xD800)}

    text = pretty_json_text(value)

    assert text == '{\n  "city": "São Paulo",\n  "key": ' + json.dumps(chr(0xD800)) + "\n}"
    assert text.encode("utf-8")
    assert json.loads(text) == value


def and_it_still_escapes_control_characters_and_DEL():
    assert pretty_json_text({"key": "a\tb\nc"}) == '{\n  "key": "a\\tb\\nc"\n}'
    # -- DEL is ASCII, but `json.dumps()` escapes it by default; keeping that escape leaves the text
    # -- and element ids of all-ASCII content as they were --
    value = {"key": "a" + chr(0x7F) + "b"}

    assert pretty_json_text(value) == '{\n  "key": ' + json.dumps(value["key"]) + "\n}"
