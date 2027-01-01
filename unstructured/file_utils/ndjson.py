"""
Adds support for working with newline-delimited JSON (ndjson) files. This format is useful for
streaming json content that would otherwise not be possible using raw JSON files.
"""

import json
import re
from functools import partial
from typing import IO, Any, Callable, Iterable

# NOTE(tanishqbaweja): the line breaks `str.splitlines()` splits on, except U+0085, U+2028 and
# U+2029. JSON allows those three unescaped inside a string, so splitting on them could cut a
# record; `parse_line()` handles them between records. The others are control characters, which
# JSON doesn't allow unescaped inside a string.
_LINE_BREAK = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e]")


def dumps(obj: Iterable[dict[str, Any]], **kwargs) -> str:
    """
    Converts an iterable of dictionaries into newline-delimited JSON.

    Indentation is disabled to keep each record on one line.

    Args:
        obj (Iterable[dict[str, Any]]): Dictionaries to convert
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


def split_lines(text: str) -> list[str]:
    """Split newline-delimited JSON `text` into its lines.

    Like `str.splitlines()`, except that U+0085, U+2028 and U+2029 don't end a line, because a JSON
    string can hold them. Use `parse_line()` to parse a line, which can hold several records when
    one of these characters separates them.

    Args:
        text (str): Newline-delimited JSON

    Returns:
        list[str]: The lines of `text`, without their line breaks
    """
    lines = _LINE_BREAK.split(text)
    # -- like `str.splitlines()`, a final line break doesn't start another line --
    if lines[-1] == "":
        lines.pop()
    return lines


def parse_line(line: str, parse: Callable[[str], Any]) -> list[Any]:
    """Parse a `line` from `split_lines()` into its records, normally a single one.

    Outside a JSON string, a U+0085, U+2028 or U+2029 isn't part of a record. So a line that doesn't
    parse as a whole is split at these characters, and each piece that isn't blank is parsed on its
    own. A line that parses is never split.

    Args:
        line (str): A line of newline-delimited JSON
        parse (Callable[[str], Any]): Parses one record, e.g. `json.loads`

    Returns:
        list[Any]: The records in `line`

    Raises:
        json.JSONDecodeError: If neither the line nor each of its pieces is a JSON value
    """
    try:
        return [parse(line)]
    except json.JSONDecodeError:
        pieces = [piece for piece in line.splitlines() if piece.strip()]
        if not pieces or pieces == [line]:
            raise
        return [parse(piece) for piece in pieces]


def loads(s: str, **kwargs) -> list[dict[str, Any]]:
    """
    Converts the raw string into a list of dictionaries

    Args:
        s (str): Raw string to convert
        **kwargs: Additional keyword arguments to pass to json.loads

    Returns:
        list[dict[str, Any]]: List of dictionaries parsed from the input string
    """
    parse = partial(json.loads, **kwargs)
    return [record for line in split_lines(s) for record in parse_line(line, parse)]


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
