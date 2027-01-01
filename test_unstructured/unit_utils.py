"""Utilities that ease unit-testing."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import difflib
import io
import json
import pathlib
import sys
import types
import wave
from typing import Any, Iterator, List, Optional
from unittest.mock import (
    ANY,
    MagicMock,
    Mock,
    PropertyMock,
    call,
    create_autospec,
    mock_open,
    patch,
)

import pytest
import requests
from lxml.html import fragment_fromstring
from pytest import CaptureFixture, FixtureRequest, LogCaptureFixture, MonkeyPatch  # noqa: PT013

from unstructured.documents.elements import Element
from unstructured.documents.html_sanitization import sanitize_html_markup
from unstructured.partition.utils.constants import PartitionStrategy
from unstructured.staging.base import elements_from_json, elements_to_json

__all__ = (
    "ANY",
    "CaptureFixture",
    "FixtureRequest",
    "LogCaptureFixture",
    "MagicMock",
    "Mock",
    "MonkeyPatch",
    "call",
    "class_mock",
    "function_mock",
    "initializer_mock",
    "instance_mock",
    "method_mock",
    "property_mock",
)

# -- lxml 5's parser drops control characters, so the sanitizer never sees one to replace --
skip_if_parser_drops_control_characters = pytest.mark.skipif(
    fragment_fromstring("<p>a\x0bb</p>").text == "ab",
    reason="the installed lxml's HTML parser drops control characters",
)


def silent_wav() -> bytes:
    """Generate a short, silent mono PCM WAV without any audio dependencies."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(160))
    return buffer.getvalue()


def long_xref_stream_pdf() -> bytes:
    """Generate a minimal one-page PDF with /Type after a long XRef stream dictionary entry."""
    pdf = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj_num, obj in enumerate(
        (
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 32 32] >>",
        ),
        start=1,
    ):
        offsets.append(len(pdf))
        pdf.extend(str(obj_num).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
    xref_offset = len(pdf)
    offsets.append(xref_offset)
    # -- /W [1 4 2]: type, byte offset, generation number --
    entries = b"\x00\x00\x00\x00\x00\xff\xff" + b"".join(
        b"\x01" + offset.to_bytes(4, "big") + b"\x00\x00" for offset in offsets[1:]
    )
    pdf.extend(
        b"4 0 obj\n<< /Padding (" + b"p" * 4096 + b") /Type /XRef /Size 5 /Root 1 0 R"
        b" /W [1 4 2] /Length "
        + str(len(entries)).encode()
        + b" >>\nstream\n"
        + entries
        + b"\nendstream\nendobj\nstartxref\n"
        + str(xref_offset).encode()
        + b"\n%%EOF\n"
    )
    return bytes(pdf)


def ascii_pdf() -> bytes:
    """Generate a minimal one-page PDF containing only ASCII, with a classic XRef table."""
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj_num, obj in enumerate(
        (
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 32 32] >>",
        ),
        start=1,
    ):
        offsets.append(len(pdf))
        pdf.extend(str(obj_num).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n"
        + str(xref_offset).encode()
        + b"\n%%EOF\n"
    )
    return bytes(pdf)


def pdf_language_doc_path(strategy: str) -> str:
    """Use all French OLAP pages for FAST, or original pages 1 and 12 for OCR/HI_RES.

    The reduced fixture numbers those original pages as 1 and 2, respectively.
    """
    return example_doc_path(
        "language-docs/fr_olap.pdf"
        if strategy == PartitionStrategy.FAST
        else "language-docs/fr_olap-first-last.pdf"
    )


def assert_round_trips_through_JSON(elements: List[Element]) -> None:
    """Raises AssertionError if `elements -> JSON -> List[Element] -> JSON` are not equal.

    The procedure is:

        1. Serialize `elements` to (original) JSON.
        2. Deserialize that JSON to `List[Element]`.
        3. Serialize that `List[Element]` to JSON.
        3. Compare the original and round-tripped JSON, raise if they are different.

    Deserializing sanitizes `metadata.text_as_html`, which can rewrite its markup (an entity such
    as `&#x27;` comes back as `'`), so the original side is compared in its sanitized form.
    """
    original_json = elements_to_json(elements)
    assert original_json is not None

    round_tripped_elements = elements_from_json(text=original_json)

    round_tripped_json = elements_to_json(round_tripped_elements)
    assert round_tripped_json is not None

    expected_elements = copy.deepcopy(elements)
    _normalize_text_as_html(expected_elements)
    expected_json = elements_to_json(expected_elements)
    assert expected_json is not None

    assert round_tripped_json == expected_json, _diff(
        "JSON differs:", round_tripped_json, expected_json
    )


def _normalize_text_as_html(elements: List[Element]) -> None:
    """Rewrite `text_as_html` as rehydration does, including nested elements.

    A value that is not a string is dropped on rehydration, so it is `None` here.
    """
    for element in elements:
        value = element.metadata.text_as_html
        element.metadata.text_as_html = (
            sanitize_html_markup(value) if isinstance(value, str) else None
        )
        if element.metadata.orig_elements:
            _normalize_text_as_html(element.metadata.orig_elements)
        for pair in element.metadata.key_value_pairs or []:
            for part in (pair["key"], pair["value"]):
                if part is not None and part["custom_element"] is not None:
                    _normalize_text_as_html([part["custom_element"]])


def assign_hash_ids(elements: list[Element]) -> list[Element]:
    """Updates the `id` attribute of each element to a hash."""
    for idx, element in enumerate(elements):
        element.id_to_hash(idx)
    return elements


def _diff(heading: str, actual: str, expected: str):
    """Diff of actual compared to expected.

    "+" indicates unexpected lines actual, "-" indicates lines missing from actual.
    """
    expected_lines = expected.splitlines(keepends=True)
    actual_lines = actual.splitlines(keepends=True)
    heading = "diff: '+': unexpected lines in actual, '-': lines missing from actual\n"
    return heading + "".join(difflib.Differ().compare(actual_lines, expected_lines))


@contextlib.contextmanager
def default_recursion_limit() -> Iterator[None]:
    """Run the block under CPython's default recursion limit, whatever earlier code set."""
    original_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)
    try:
        yield
    finally:
        sys.setrecursionlimit(original_limit)


def json_parses_deeper_than_it_pretty_prints(text: str) -> bool:
    """True when `json.loads()` accepts `text` but pretty-printing the result exceeds recursion.

    Whether this happens depends on the interpreter's JSON scanner and encoder implementation,
    which differs across Python versions and patch releases.
    """
    try:
        value = json.loads(text)
    except RecursionError:
        return False
    try:
        json.dumps(value, indent=2, sort_keys=True)
    except RecursionError:
        return True
    return False


def example_doc_path(file_name: str) -> str:
    """Resolve the absolute-path to `file_name` in the example-docs directory."""
    example_docs_dir = pathlib.Path(__file__).parent.parent / "example-docs"
    file_path = example_docs_dir / file_name
    return str(file_path.resolve())


def example_doc_text(file_name: str) -> str:
    """Contents of example-doc `file_name` as text (decoded as utf-8)."""
    with open(example_doc_path(file_name)) as f:
        return f.read()


def http_response(body: bytes, content_type: str) -> requests.Response:
    """A 200 `requests.Response` of `body`, with `.encoding` set the way `requests` sets it.

    `HTTPAdapter.build_response()` takes `.encoding` from the Content-Type header, which makes it
    ISO-8859-1 for a `text/*` type without a charset. A bare `requests.Response()` has no encoding,
    so its `.text` would guess one instead.
    """
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = content_type
    response._content = body
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


def parse_optional_datetime(datetime_str: Optional[str]) -> Optional[dt.datetime]:
    """Parse `datetime_str` to a datetime.datetime instance or None if `datetime_str` is None."""
    return dt.datetime.fromisoformat(datetime_str) if datetime_str else None


def input_path(rel_path: str) -> str:
    """Resolve the absolute-path to `rel_path` in the testfiles directory."""
    testfiles_dir = pathlib.Path(__file__).parent / "testfiles"
    file_path = testfiles_dir / rel_path
    return str(file_path.resolve())


# ------------------------------------------------------------------------------------------------
# MOCKING FIXTURES
# ------------------------------------------------------------------------------------------------
# These allow full-featured and type-safe mocks to be created simply by adding a unit-test
# fixture.
# ------------------------------------------------------------------------------------------------


def class_mock(
    request: FixtureRequest, q_class_name: str, autospec: bool = True, **kwargs: Any
) -> Mock:
    """Return mock patching class with qualified name `q_class_name`.

    The mock is autospec'ed based on the patched class unless the optional argument `autospec` is
    set to False. Any other keyword arguments are passed through to Mock(). Patch is reversed after
    calling test returns.
    """
    _patch = patch(q_class_name, autospec=autospec, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def cls_attr_mock(
    request: FixtureRequest,
    cls: type,
    attr_name: str,
    name: str | None = None,
    **kwargs: Any,
) -> Mock:
    """Return a mock for attribute `attr_name` on `cls`.

    Patch is reversed after pytest uses it.
    """
    name = request.fixturename if name is None else name
    _patch = patch.object(cls, attr_name, name=name, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def function_mock(
    request: FixtureRequest, q_function_name: str, autospec: bool = True, **kwargs: Any
) -> Mock:
    """Return mock patching function with qualified name `q_function_name`.

    Patch is reversed after calling test returns.
    """
    _patch = patch(q_function_name, autospec=autospec, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def initializer_mock(
    request: FixtureRequest, cls: type, autospec: bool = True, **kwargs: Any
) -> Mock:
    """Return mock for __init__() method on `cls`.

    The patch is reversed after pytest uses it.
    """
    _patch = patch.object(cls, "__init__", autospec=autospec, return_value=None, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def instance_mock(
    request: FixtureRequest,
    cls: type,
    name: str | None = None,
    spec_set: bool = True,
    **kwargs: Any,
) -> Mock:
    """Return a mock for an instance of `cls` that draws its spec from the class.

    The mock does not allow new attributes to be set on the instance. If `name` is missing or
    |None|, the name of the returned |Mock| instance is set to *request.fixturename*. Additional
    keyword arguments are passed through to the Mock() call that creates the mock.
    """
    name = name if name is not None else request.fixturename
    return create_autospec(cls, _name=name, spec_set=spec_set, instance=True, **kwargs)


def loose_mock(request: FixtureRequest, name: str | None = None, **kwargs: Any) -> Mock:
    """Return a "loose" mock, meaning it has no spec to constrain calls on it.

    Additional keyword arguments are passed through to Mock(). If called without a name, it is
    assigned the name of the fixture.
    """
    if name is None:
        name = request.fixturename
    return Mock(name=name, **kwargs)


def method_mock(
    request: FixtureRequest,
    cls: type,
    method_name: str,
    autospec: bool = True,
    **kwargs: Any,
) -> Mock:
    """Return mock for method `method_name` on `cls`.

    The patch is reversed after pytest uses it.
    """
    _patch = patch.object(cls, method_name, autospec=autospec, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def stdlib_fn_mock(
    request: FixtureRequest,
    std_mod: types.ModuleType,
    fn_name: str,
    autospec: bool = True,
    **kwargs: Any,
) -> Mock:
    """Return mock for function `fn_name` on `std_mod`.

    The patch is reversed after pytest uses it.
    """
    _patch = patch.object(std_mod, fn_name, autospec=autospec, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def open_mock(request: FixtureRequest, module_name: str, **kwargs: Any) -> Mock:
    """Return a mock for the builtin `open()` method in `module_name`."""
    target = "%s.open" % module_name
    _patch = patch(target, mock_open(), create=True, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def property_mock(request: FixtureRequest, cls: type, prop_name: str, **kwargs: Any) -> Mock:
    """A mock for property `prop_name` on class `cls`.

    Patch is reversed at the end of the test run.
    """
    _patch = patch.object(cls, prop_name, new_callable=PropertyMock, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def var_mock(request: FixtureRequest, q_var_name: str, **kwargs: Any) -> Mock:
    """Return a mock patching the variable with qualified name `q_var_name`.

    Patch is reversed after calling test returns.
    """
    _patch = patch(q_var_name, **kwargs)
    request.addfinalizer(_patch.stop)
    return _patch.start()


def find_text_in_elements(text: str, elements: List[Element]):
    return any(el.text.find(text) != -1 for el in elements)
