from __future__ import annotations

import re
from typing import IO, Any, Optional

import markdown
from markdown.extensions import Extension

from unstructured.documents.elements import Element
from unstructured.file_utils.encoding import read_txt_file
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.partition.html import partition_html
from unstructured.safe_http import safe_get
from unstructured.telemetry import partition_runtime_telemetry


def optional_decode(contents: str | bytes) -> str:
    if isinstance(contents, bytes):
        return contents.decode("utf-8")
    return contents


DETECTION_ORIGIN: str = "md"

_DEFAULT_MARKDOWN_EXTENSIONS: list[str] = ["tables", "fenced_code"]

# -- a YAML front-matter block: a `---` line at the very start of the document, closed by a
# -- `---` or `...` line --
_FRONT_MATTER_RE = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(?P<body>.*?)^(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)",
    re.DOTALL | re.MULTILINE,
)
# -- `key: value` with a key as static site generators spell it: one lowercase word. Prose such as
# -- `Notice: ...` or `See also: ...` does not match.
_FRONT_MATTER_ENTRY_RE = re.compile(r"(?P<key>[a-z_][\w.-]*):(?:[ \t]+(?P<value>.*))?")
_BLOCK_SCALAR_RE = re.compile(r"[|>][+-]?(?:[ \t]+#.*)?")
_FLOW_INDICATORS = ",[]{}"
# -- characters that cannot start a plain YAML scalar --
_PLAIN_SCALAR_EXCLUDED_START = "*&!%@`|>#,[]{}-?:'\""


def _skip_spaces(value: str, i: int) -> int:
    while i < len(value) and value[i] in " \t":
        i += 1
    return i


def _end_of_quoted(value: str, i: int) -> int:
    """Index just after the quoted scalar that starts at `value[i]`, or -1 when it is not closed."""
    quote = value[i]
    i += 1
    while i < len(value):
        if quote == '"' and value[i] == "\\":
            i += 2
            continue
        if value[i] == quote:
            # -- in a single-quoted scalar, `''` is an escaped quote --
            if quote == "'" and value[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return -1


def _end_of_flow_plain(value: str, i: int, in_mapping: bool) -> int:
    """Index just after the plain scalar in a flow collection at `value[i]`, or -1 if none.

    The scalar ends at a flow indicator, and in a mapping also at a `:` that ends a key.
    """
    if i >= len(value) or value[i] in _PLAIN_SCALAR_EXCLUDED_START:
        return -1
    start = i
    while i < len(value) and value[i] not in _FLOW_INDICATORS:
        if value[i] == ":" and (i + 1 == len(value) or value[i + 1] in " \t" + _FLOW_INDICATORS):
            if not in_mapping:
                return -1
            break
        if value[i] == "#" and value[i - 1] in " \t":
            return -1
        i += 1
    return i if value[start:i].strip() else -1


def _end_of_flow_node(value: str, i: int, in_mapping: bool) -> int:
    """Index just after the flow node at `value[i]`: a collection, quoted or plain scalar."""
    if i >= len(value):
        return -1
    if value[i] in "[{":
        return _end_of_flow_collection(value, i)
    if value[i] in "'\"":
        return _end_of_quoted(value, i)
    return _end_of_flow_plain(value, i, in_mapping)


def _end_of_flow_collection(value: str, i: int) -> int:
    """Index just after the flow sequence or mapping that starts at `value[i]`, or -1.

    Entries must be separated by commas, so text that only nests brackets, such as the wrapped
    Markdown reference link `[[guide][install]]`, is not a flow collection.
    """
    in_mapping = value[i] == "{"
    closing = "}" if in_mapping else "]"
    i = _skip_spaces(value, i + 1)
    while i < len(value) and value[i] != closing:
        i = _end_of_flow_node(value, i, in_mapping)
        if i < 0:
            return -1
        i = _skip_spaces(value, i)
        if in_mapping and i < len(value) and value[i] == ":":
            i = _skip_spaces(value, i + 1)
            if i < len(value) and value[i] not in ",}":
                i = _end_of_flow_node(value, i, in_mapping)
                if i < 0:
                    return -1
                i = _skip_spaces(value, i)
        if i < len(value) and value[i] == ",":
            i = _skip_spaces(value, i + 1)
        elif i < len(value) and value[i] != closing:
            return -1
    return i + 1 if i < len(value) else -1


def _is_yaml_value(value: str) -> bool:
    """True when `value` is a complete single-line YAML scalar or flow collection."""
    if value[0] in "[{":
        return _end_of_flow_collection(value, 0) == len(value)
    if value[0] in "'\"":
        return _end_of_quoted(value, 0) == len(value)
    # -- these characters cannot start a plain YAML scalar, and `: ` cannot appear inside one --
    return value[0] not in "*&!%@`|>,]}#" and not re.search(r":(?:\s|$)", value)


def _is_yaml_metadata(body: str) -> bool:
    """True when every line of `body` belongs to a YAML mapping as used for front matter.

    This accepts a conservative subset of YAML: `key: value` entries; under a key with no value,
    either a list (whose items may be mappings, continued at the item's indentation) or a mapping of
    `key: value` entries at one indentation; and block scalars, whose lines keep the indentation of
    their first line. Everything that is also ordinary Markdown is rejected, including blank lines,
    headings (which look like YAML comments), and lines of prose, and so is anything outside this
    subset, so text that only resembles front matter is never discarded.
    """
    keys: set[str] = set()
    # -- what the indented lines after the current key may be: None means no such line is allowed --
    nested: Optional[str] = None
    # -- indentation of the lines of the current block scalar, list items, the keys that continue
    # -- the current list item (None when the item is a scalar), and the nested mapping's keys --
    scalar_indent: Optional[int] = None
    list_indent: Optional[int] = None
    item_indent: Optional[int] = None
    mapping_indent: Optional[int] = None

    for line in body.splitlines():
        content = line.strip()
        if not content:
            return False
        indent = len(line) - len(line.lstrip(" "))
        # -- YAML does not allow tabs in indentation --
        if line[indent] == "\t":
            return False

        if nested == "block scalar" and indent > 0:
            if scalar_indent is None:
                scalar_indent = indent
            elif indent < scalar_indent:
                return False
            continue

        if nested == "collection" and (content == "-" or content.startswith("- ")):
            if mapping_indent is not None or list_indent not in (None, indent):
                return False
            list_indent = indent
            item = content[2:].strip()
            entry = _FRONT_MATTER_ENTRY_RE.fullmatch(item)
            value = (entry.group("value") or "").strip() if entry else item
            if not value or not _is_yaml_value(value):
                return False
            item_indent = indent + 2 if entry else None
            continue

        entry = _FRONT_MATTER_ENTRY_RE.fullmatch(content)
        if entry is None:
            return False
        value = (entry.group("value") or "").strip()
        is_block_scalar = bool(_BLOCK_SCALAR_RE.fullmatch(value))
        if value and not is_block_scalar and not _is_yaml_value(value):
            return False
        if indent > 0:
            if nested != "collection" or is_block_scalar or not value:
                return False
            if list_indent is not None:
                if indent != item_indent:
                    return False
            elif mapping_indent not in (None, indent):
                return False
            else:
                mapping_indent = indent
            continue

        if entry.group("key") in keys:
            return False
        keys.add(entry.group("key"))
        nested = "block scalar" if is_block_scalar else None if value else "collection"
        scalar_indent = list_indent = item_indent = mapping_indent = None

    return bool(keys)


def _strip_front_matter(text: str) -> str:
    """Return `text` without a leading YAML front-matter block, as used by static site generators.

    Python-Markdown has no notion of front matter, so the block would be rendered as a thematic
    break plus a paragraph, or as a setext heading when the block has one line. The block is removed
    only when all of it is YAML metadata, so a document that starts with a thematic break followed
    by ordinary content is not changed.
    """
    match = _FRONT_MATTER_RE.match(text)
    if match is None or not _is_yaml_metadata(match.group("body")):
        return text
    return text[match.end() :]


def _validate_markdown_extensions(extensions: Any) -> list[Any]:
    """Return ``extensions`` if it is a list of strings and/or ``Extension`` instances.

    Python-Markdown accepts extension entry points as registered names (``str``) or configured
    ``Extension`` instances; both are supported here. Any other shape raises ``ValueError``.
    """
    if not isinstance(extensions, list):
        raise ValueError(
            "'extensions' must be a list of extension names (str) and/or "
            f"markdown.extensions.Extension instances, got {type(extensions).__name__!r}"
        )
    for item in extensions:
        if not isinstance(item, (str, Extension)):
            raise ValueError(
                "Each entry in 'extensions' must be a str or markdown.extensions.Extension "
                f"instance, got {type(item).__name__}: {item!r}"
            )
    return extensions


@partition_runtime_telemetry("md")
def partition_md(
    filename: str | None = None,
    file: IO[bytes] | None = None,
    text: str | None = None,
    url: str | None = None,
    metadata_filename: str | None = None,
    metadata_last_modified: str | None = None,
    languages: Optional[list[str]] = None,
    *,
    encoding: str | None = None,
    skip_front_matter: bool = False,
    **kwargs: Any,
) -> list[Element]:
    """Partitions a markdown file into its constituent elements

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    text
        The string representation of the markdown document.
    url
        The URL of a webpage to parse. Only for URLs that return a markdown document.
    metadata_last_modified
        The last modified date for the document.
    languages
        The languages present in the document. Use ``["auto"]`` to detect (default when None).
        Use ``[""]`` to disable language detection.
    encoding
        The source encoding for filename, file, or URL bytes. When None, local files use
        best-effort detection and URLs use the HTTP response's encoding. An explicit
        encoding is decoded strictly and is never replaced by an automatic guess.
    skip_front_matter
        When True, a YAML front-matter block at the start of the document (`---` ... `---`), as used
        by Jekyll, Hugo, Docusaurus and similar tools, is removed before partitioning, so it
        produces no elements: no `Title` or `NarrativeText` for its lines, nothing for the first
        `---`, and no text from it in the chunks built from the elements. Headings after the block
        keep their hierarchy. Because the elements change, so can their IDs and `parent_id`s, and
        Markdown extensions in `extensions` no longer see the block. The block is removed only when
        all of it is YAML metadata; anything else, such as a line of prose or a reference link,
        keeps the whole block. The default, False, leaves the document unchanged, as before this
        option existed. `partition()` forwards it too, e.g. `partition(filename="post.md",
        skip_front_matter=True)`.

    Other keyword arguments are forwarded to ``partition_html``. In addition, ``extensions`` may be
    passed to ``markdown.markdown()`` as a list of registered extension names (``str``) and/or
    configured ``markdown.extensions.Extension`` instances. The default is
    ``["tables", "fenced_code"]``. Pass e.g. ``extensions=["tables"]`` if you need the legacy
    behavior where ``#`` inside unfenced content is parsed as a heading (see #4006).
    """
    # -- an empty document yields no elements, like the other text-based partitioners --
    if text == "" and file is None and filename is None and url is None:
        return []

    if text is None:
        text = ""

    # -- verify that only one of the arguments was provided --
    exactly_one(filename=filename, file=file, text=text, url=url)

    last_modified = get_last_modified_date(filename) if filename else None

    if filename is not None:
        _, text = read_txt_file(filename=filename, encoding=encoding)

    elif file is not None:
        _, text = read_txt_file(file=file, encoding=encoding)

    elif url is not None:
        response = safe_get(url)
        if not response.ok:
            raise ValueError(f"URL return an error: {response.status_code}")

        content_type = response.headers.get("Content-Type", "")
        if not content_type.startswith("text/markdown"):
            raise ValueError(
                f"Expected content type text/markdown. Got {content_type}.",
            )

        text = response.content.decode(encoding) if encoding else response.text

    # -- optional markdown extensions; default matches historical partition_md behavior --
    extensions = _validate_markdown_extensions(
        kwargs.pop("extensions", _DEFAULT_MARKDOWN_EXTENSIONS)
    )

    if skip_front_matter:
        text = _strip_front_matter(text)

    html = markdown.markdown(text, extensions=extensions)

    html_kwargs: dict[str, Any] = {
        "text": html,
        "metadata_filename": metadata_filename or filename,
        "metadata_file_type": FileType.MD,
        "metadata_last_modified": metadata_last_modified or last_modified,
        "detection_origin": DETECTION_ORIGIN,
        **kwargs,
    }
    if languages is not None:
        html_kwargs["languages"] = languages
    return partition_html(**html_kwargs)
