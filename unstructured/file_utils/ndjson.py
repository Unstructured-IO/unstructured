"""
Adds support for working with newline-delimited JSON (ndjson) files. This format is useful for
streaming json content that would otherwise not be possible using raw JSON files.
"""

import json
from typing import IO, Any, AnyStr


def split_lines(s: AnyStr) -> list[AnyStr]:
    """
    Splits an ndjson document into its non-blank lines

    Only "\n" ends a line (a "\r" before it is JSON whitespace). `str.splitlines()` also breaks
    on U+0085, U+2028 and U+2029, which a JSON string may contain unescaped, and so would cut a
    record that contains one in two. Bytes are split on b"\n", so `load()` still accepts a
    file opened in binary mode.

    Args:
        s (str | bytes): Raw document to split

    Returns:
        list[str] | list[bytes]: The lines that hold a JSON value, in order
    """
    if isinstance(s, str):
        return [line for line in s.split("\n") if line.strip()]
    return [line for line in s.split(b"\n") if line.strip()]


def dumps(obj: list[dict[str, Any]], **kwargs) -> str:
    """
    Converts the list of dictionaries into newline-delimited JSON.

    Indentation is disabled to keep each record on one line.

    Args:
        obj (list[dict[str, Any]]): List of dictionaries to convert
        **kwargs: Additional keyword arguments to pass to json.dumps

    Returns:
        str: string representation of the list of dictionaries
    """
    # Indent breaks ndjson formatting.
    kwargs["indent"] = None
    return "\n".join(json.dumps(each, **kwargs) for each in obj)


def dump(obj: list[dict[str, Any]], fp: IO, **kwargs) -> None:
    """
    Writes the list of dictionaries to a newline-delimited file

    Args:
        obj (list[dict[str, Any]]): List of dictionaries to convert
        fp (IO): File pointer to write the string representation to
        **kwargs: Additional keyword arguments to pass to json.dumps

    Returns:
        None
    """
    text = dumps(obj, **kwargs)
    fp.write(text)


def loads(s: str, **kwargs) -> list[dict[str, Any]]:
    """
    Converts the raw string into a list of dictionaries

    Args:
        s (str): Raw string to convert
        **kwargs: Additional keyword arguments to pass to json.loads

    Returns:
        list[dict[str, Any]]: List of dictionaries parsed from the input string
    """
    return [json.loads(line, **kwargs) for line in split_lines(s)]


def load(fp: IO, **kwargs) -> list[dict[str, Any]]:
    """
    Converts the contents of the file into a list of dictionaries

    Args:
        fp (IO): File pointer to read the string representation from
        **kwargs: Additional keyword arguments to pass to json.loads

    Returns:
        list[dict[str, Any]]: List of dictionaries parsed from the file
    """
    return loads(fp.read(), **kwargs)
