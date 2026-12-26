from __future__ import annotations

import re
from typing import IO, Any, Optional

import markdown
from markdown.extensions import Extension
from markdown.extensions.attr_list import get_attrs_and_remainder
from markdown.extensions.fenced_code import FencedBlockPreprocessor
from markdown.preprocessors import Preprocessor

from unstructured.documents.elements import Element
from unstructured.file_utils.encoding import read_response_text, read_txt_file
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


class _FenceInfoPreprocessor(Preprocessor):
    """Shortens the info string of a fenced code block to its language where it has to be.

    Any text can follow the language on an opening fence, e.g. "```python title="app.py"". The
    `fenced_code` extension only accepts its own options there. It would not recognize the block and
    would read its closing fence as the opening one of another block, turning the text up to the
    next fence into code.
    """

    FENCE_RE = re.compile(r"(?P<fence>`{3,}(?=[^`]*$)|~{3,})[ ]*\.?(?P<lang>[\w#.+-]*)")
    CLOSING_FENCE_RE = re.compile(r"(?P<indent>[ ]{0,3})(?P<fence>`{3,}|~{3,})[ ]*")

    def run(self, lines: list[str]) -> list[str]:
        out = list(lines)
        closers = [
            (idx, match["indent"], match["fence"])
            for idx, line in enumerate(lines)
            if (match := self.CLOSING_FENCE_RE.fullmatch(line))
        ]
        next_closer = 0
        unclosed: set[tuple[str, bool]] = set()

        def closing_idx(fence: str, exact: bool) -> int | None:
            """Index of the next line that closes `fence`, None without one."""
            if (fence, exact) not in unclosed:
                for n in range(next_closer, len(closers)):
                    idx, indent, closer = closers[n]
                    if closer == fence and not indent:
                        return idx
                    if not exact and closer.startswith(fence):
                        return idx
                # -- so no later line closes it either --
                unclosed.add((fence, exact))
            return None

        i = 0
        while i < len(lines):
            while next_closer < len(closers) and closers[next_closer][0] <= i:
                next_closer += 1
            end = None
            if fence_match := re.match(r"`{3,}|~{3,}", lines[i]):
                fence = fence_match.group()
                opening_fence = None
                if self._is_accepted(lines[i], fence):
                    opening_fence = lines[i]
                    # -- `fenced_code` only closes a block with the same fence --
                    end = closing_idx(fence, exact=True)
                elif match := self.FENCE_RE.match(lines[i]):
                    opening_fence = f"{fence}{match['lang']}"
                if opening_fence is not None and end is None:
                    # -- the closing fence can also be indented or longer, which `fenced_code`
                    # -- does not accept
                    end = closing_idx(fence, exact=False)
                    if end is not None:
                        out[i], out[end] = opening_fence, fence
            i = (i if end is None else end) + 1
        return out

    @staticmethod
    def _is_accepted(line: str, fence: str) -> bool:
        """True when `fenced_code` reads `line` as the opening fence of a block."""
        match = FencedBlockPreprocessor.FENCED_BLOCK_RE.match(f"{line}\n{fence}")
        if match is None:
            return False
        # -- it skips a block with text after the braces, e.g. "```{.js} {1,3}" --
        attrs = match["attrs"]
        return not attrs or not get_attrs_and_remainder(attrs)[1]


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
        best-effort detection, and URLs use the charset in the response's Content-Type header.
        A response that declares no charset is read as UTF-8 when it is valid UTF-8, and as
        ISO-8859-1 otherwise. An explicit encoding is decoded strictly and is never replaced by
        an automatic guess.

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

        text = read_response_text(response, encoding=encoding)

    # -- optional markdown extensions; default matches historical partition_md behavior --
    extensions = _validate_markdown_extensions(
        kwargs.pop("extensions", _DEFAULT_MARKDOWN_EXTENSIONS)
    )

    md = markdown.Markdown(extensions=extensions)
    # -- another extension can register its own preprocessor, which may use the whole info string --
    if (
        "fenced_code_block" in md.preprocessors
        and type(md.preprocessors["fenced_code_block"]) is FencedBlockPreprocessor
    ):
        # -- just before `fenced_code`, which has priority 25 --
        md.preprocessors.register(_FenceInfoPreprocessor(md), "fence_info", 26)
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
