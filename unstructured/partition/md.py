from __future__ import annotations

import re
from html import escape, unescape
from typing import IO, Any, Optional

import markdown
from markdown.extensions import Extension
from markdown.postprocessors import Postprocessor
from markdown.preprocessors import Preprocessor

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


class _IndentedFencePreprocessor(Preprocessor):
    """Puts a one-line token in place of each fenced code block that `fenced_code` left behind.

    That extension only finds a fence at the start of a line, so the code in a list item, which is
    indented, would be read as Markdown. The token keeps the indentation of the fence, so
    Python-Markdown decides where it belongs, and `_IndentedFencePostprocessor` fills it in.
    """

    # -- a fence can follow a list marker on the same line --
    FENCE_RE = re.compile(r"([ ]*(?:(?:[*+-]|\d+\.)[ ]+)?)(?:(`{3,})[^`]*|(~{3,}).*)$")

    def __init__(self, md: markdown.Markdown):
        super().__init__(md)
        self.blocks: list[list[str]] = []

    def run(self, lines: list[str]) -> list[str]:
        self.blocks = []
        out: list[str] = []
        block: list[str] = []  # -- the lines of the open code block --
        prefix = fence = ""

        for line in lines:
            text = line.strip()
            indent = len(line) - len(line.lstrip(" "))

            if block:
                is_closing = len(text) >= len(fence) and not text.strip(fence[0])
                if is_closing and indent < len(prefix) + 4:
                    out.append(f"{prefix}\x02fence{len(self.blocks)}\x03")
                    self.blocks.append([*(code[len(prefix) :] for code in block), text])
                    block = []
                    continue
                if not text or indent >= len(prefix):
                    block.append(line)
                    continue
                # -- the text around the code ended first, so that was not a code block --
                out += block
                block = []

            match = self.FENCE_RE.match(line)
            if match and match.group(1):
                prefix, fence = match.group(1), match.group(2) or match.group(3)
                block = [line]
            else:
                out.append(line)

        return out + block


class _IndentedFencePostprocessor(Postprocessor):
    """Fills in the tokens of `_IndentedFencePreprocessor`."""

    TAG_OR_TOKEN_RE = re.compile(r"<(/?)(pre|code)\b|\x02fence(\d+)\x03", re.IGNORECASE)

    def __init__(self, md: markdown.Markdown, preprocessor: _IndentedFencePreprocessor):
        super().__init__(md)
        self.preprocessor = preprocessor

    def run(self, text: str) -> str:
        literal = ""  # -- the open `pre` or `code` tag, in which a fence is part of the text --

        def replace(match: re.Match[str]) -> str:
            nonlocal literal
            slash, tag, number = match.groups()
            if tag:
                tag = tag.lower()
                if not slash:
                    literal = literal or tag
                elif tag == literal:
                    literal = ""
                return match.group()

            lines = self.preprocessor.blocks[int(number)]
            if not literal:
                code = "\n".join(lines[1:-1])
                return f"<pre><code>{escape(code)}\n</code></pre>"
            before = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
            indent = " " * len(unescape(before.rpartition(">")[2]))
            return escape(f"\n{indent}".join(lines))

        return self.TAG_OR_TOKEN_RE.sub(replace, text)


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
        if content_type.partition(",")[0].partition(";")[0].strip().lower() != "text/markdown":
            raise ValueError(
                f"Expected content type text/markdown. Got {content_type}.",
            )

        text = response.content.decode(encoding) if encoding else response.text

    # -- optional markdown extensions; default matches historical partition_md behavior --
    extensions = _validate_markdown_extensions(
        kwargs.pop("extensions", _DEFAULT_MARKDOWN_EXTENSIONS)
    )

    md = markdown.Markdown(extensions=extensions)
    if "fenced_code_block" in md.preprocessors:
        # -- right after `fenced_code` (25), so the fences it takes are already gone --
        fences = _IndentedFencePreprocessor(md)
        md.preprocessors.register(fences, "indented_fence", 24)
        # -- after all others, so a token in raw HTML is filled in too --
        md.postprocessors.register(_IndentedFencePostprocessor(md, fences), "indented_fence", -1)

    html = md.convert(text)

    html_kwargs: dict[str, Any] = {
        "text": html,
        # Preserve provenance without making an empty conversion fetch the URL as HTML.
        "url": url if html.strip() else None,
        "metadata_filename": metadata_filename or filename,
        "metadata_file_type": FileType.MD,
        "metadata_last_modified": metadata_last_modified or last_modified,
        "detection_origin": DETECTION_ORIGIN,
        **kwargs,
    }
    if languages is not None:
        html_kwargs["languages"] = languages
    return partition_html(**html_kwargs)
