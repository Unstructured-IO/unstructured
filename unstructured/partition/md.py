from __future__ import annotations

import re
from html import escape
from typing import IO, Any, Optional

import markdown
from markdown.extensions import Extension
from markdown.extensions.fenced_code import FencedCodeExtension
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
    """Stores the fenced code blocks that the `fenced_code` extension leaves in place.

    That extension only finds a fence at the start of a line, so the code in a list item, which is
    indented, would be read as Markdown.
    """

    LIST_MARKER_RE = re.compile(r"[ ]*(?:[*+-]|\d+\.)[ ]+")
    FENCE_RE = re.compile(r"(`{3,})[^`]*$|(~{3,})")

    def run(self, lines: list[str]) -> list[str]:
        out: list[str] = []
        code: list[str] = []  # -- the opening line and the code after it, while in a code block --
        prefix = fence = ""
        in_list = after_blank = False

        for line in lines:
            text = line.lstrip(" ")
            indent = len(line) - len(text)

            if code:
                stripped = text.rstrip()
                if len(stripped) >= len(fence) and not stripped.strip(fence[0]):
                    out += self._stored(prefix, code[1:], in_list)
                    code = []
                    continue
                if not in_list or not text or indent >= len(prefix):
                    code.append(line)
                    continue
                # -- the list item ended before the code did, so that was not a code block --
                out += code
                code = []

            marker = self.LIST_MARKER_RE.match(line)
            if marker and (in_list or indent < 4):
                in_list = True
            elif text and indent == 0 and after_blank:
                in_list = False
            after_blank = not text

            prefix = marker.group() if marker and in_list else " " * indent
            match = self.FENCE_RE.match(line, len(prefix))
            # -- outside a list, four spaces make an indented code block --
            if match and prefix and (in_list or indent < 4):
                fence = match.group(1) or match.group(2)
                code = [line]
            else:
                out.append(line)

        return out + code

    def _stored(self, prefix: str, lines: list[str], in_list: bool) -> list[str]:
        """The lines that take the place of a code block that starts after `prefix`."""
        width = len(prefix)
        code = "\n".join(line[min(width, len(line) - len(line.lstrip(" "))) :] for line in lines)
        placeholder = self.md.htmlStash.store(f"<pre><code>{escape(code)}\n</code></pre>")
        if prefix.strip():
            return [prefix + placeholder, ""]
        # -- Python-Markdown needs four spaces to keep a block in its list item --
        return ["", " " * (max(width, 4) if in_list else 0) + placeholder, ""]


class _IndentedFenceExtension(Extension):
    def extendMarkdown(self, md: markdown.Markdown) -> None:
        # -- right after `fenced_code` (25), so the fences it takes are already gone --
        md.preprocessors.register(_IndentedFencePreprocessor(md), "indented_fence", 24)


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

    if any(e == "fenced_code" or isinstance(e, FencedCodeExtension) for e in extensions):
        extensions = [*extensions, _IndentedFenceExtension()]

    html = markdown.markdown(text, extensions=extensions)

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
