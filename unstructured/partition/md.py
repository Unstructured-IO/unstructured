from __future__ import annotations

import re
import xml.etree.ElementTree as etree
from typing import IO, Any, Iterator, Optional

import markdown
from markdown.blockparser import BlockParser
from markdown.blockprocessors import BlockProcessor
from markdown.extensions import Extension
from markdown.extensions.fenced_code import FencedBlockPreprocessor
from markdown.preprocessors import Preprocessor
from markdown.util import STX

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


# -- As in CommonMark, an item must have text and a numbered list must start at 1. A wrapped line
# -- that starts with a number, like "2024. It was", is then still part of its paragraph.
_LIST_START_RE = re.compile(r"[ ]{0,3}(?:[*+-]|1\.)[ ][*+ -]*[^*+ -]")
_LIST_ITEM_RE = re.compile(r"(?:[*+-]|\d+\.)[ ]")


def _bare_line(line: str) -> str:
    """`line` without its indentation and the markers of the blockquotes it is in."""
    return line.strip("> ")


class _CodeLineFinder(Preprocessor):
    """Collects the lines of code and raw HTML that Python-Markdown reads as text.

    The `fenced_code` extension leaves a fence in place when it is indented, in a blockquote or has
    an info string like `js title="app.js"`. Python-Markdown then divides it into blocks at each
    blank line, and nothing in a block shows that it is from a code fence, so this looks for the
    fences in the whole document first. As in CommonMark, a fence ends at a bare fence of the same
    character that is at least as long, or where the blockquote or list item it is in ends.

    The document is not changed, so Python-Markdown reads the code as it does without this.
    """

    QUOTE_RE = re.compile(r"[ ]{0,3}>[ ]?")
    # -- a line like "* * *", which is not a list in a list --
    BREAK_RE = re.compile(r"[ ]{0,3}([*-])(?:[ ]*\1){2,}[ ]*$")
    # -- a list marker with the space after it, or the indentation of a code block --
    INDENT_RE = re.compile(r"[ ]{0,3}(?:[*+-]|\d{1,9}[.)])(?:[ ]{1,4}(?=[^ ])|[ ]|$)|[ ]{4}")
    # -- the start of a footnote or a definition, whose other lines are indented by four columns --
    NOTE_RE = re.compile(r"[ ]{0,3}(?:\[\^[^\]]*\]:|:(?=[ ]))[ ]*")

    FENCE_RE = re.compile(r"[ ]{0,3}(`{3,}(?=[^`]*$)|~{3,})")
    HTML_RE = re.compile(r"[ ]{0,3}<(!--|/?[a-zA-Z][a-zA-Z0-9]*)")
    COMMENT_END_RE = re.compile(r".*-->")
    RAW_TEXT_END_RE = re.compile(r".*</(?:pre|script|style|textarea)>", re.IGNORECASE)
    BLANK_RE = re.compile(r"[ ]*$")

    def __init__(self, md: markdown.Markdown, code_lines: set[str]):
        super().__init__(md)
        self.code_lines = code_lines

    def run(self, lines: list[str]) -> list[str]:
        self.code_lines.clear()
        # -- what the line is in, outermost first: 0 for a blockquote, otherwise the number of
        # -- columns a list item is indented by --
        containers: list[int] = []
        # -- matches the last line of the code or raw HTML that the line is in --
        end_re: re.Pattern[str] | None = None
        is_after_blank = False

        for line, is_taken_out in self._iter_lines(lines):
            if not line and is_after_blank:
                # -- only the first of several blank lines can end a blockquote --
                continue
            is_after_blank = not line

            depth, start = self._match_containers(line, containers)
            if depth < len(containers):
                del containers[depth:]
                end_re = None

            if end_re is None:
                start = self._add_containers(line, start, containers)
                end_re = self._find_end(line, start)
                continue
            if not is_taken_out:
                self.code_lines.add(_bare_line(line))
            if end_re.match(line, start):
                end_re = None

        return lines

    def _iter_lines(self, lines: list[str]) -> Iterator[tuple[str, bool]]:
        """Each line, and whether `fenced_code` is about to take it out of the document."""

        def mark(match: re.Match[str]) -> str:
            # -- `fenced_code` skips a fence with more after its attributes, like "{.py} {.js}" --
            if "}" in (match["attrs"] or ""):
                return match.group()
            # -- Python-Markdown has removed STX from its input, to use it in placeholders --
            return STX + match.group().replace("\n", f"\n{STX}")

        text = "\n".join(lines)
        for preprocessor in self.md.preprocessors:
            if isinstance(preprocessor, FencedBlockPreprocessor):
                text = preprocessor.FENCED_BLOCK_RE.sub(mark, text)
        for line in text.split("\n"):
            yield line.lstrip(STX), line.startswith(STX)

    def _match_containers(self, line: str, containers: list[int]) -> tuple[int, int]:
        """How many of `containers` the line is still in, and where the rest of the line starts."""
        start = 0
        for depth, width in enumerate(containers):
            if width == 0:
                match = self.QUOTE_RE.match(line, start)
                if not match:
                    return depth, start
                start = match.end()
            elif line[start : start + width].strip():
                return depth, start
            else:
                # -- true for a blank line, which does not end a list item --
                start += width
        return len(containers), start

    def _add_containers(self, line: str, start: int, containers: list[int]) -> int:
        """Adds the ones that start on this line, and returns where the rest of the line starts."""
        if self.BREAK_RE.match(line, start):
            return start
        while True:
            if match := self.QUOTE_RE.match(line, start):
                containers.append(0)
            elif match := self.INDENT_RE.match(line, start):
                containers.append(match.end() - start)
            elif match := self.NOTE_RE.match(line, start):
                containers.append(4)
            else:
                return start
            start = match.end()

    def _find_end(self, line: str, start: int) -> re.Pattern[str] | None:
        """What ends the code or raw HTML that starts on this line and goes on after it."""
        if match := self.FENCE_RE.match(line, start):
            fence = match.group(1)
            return re.compile(rf"[ ]{{0,3}}{fence}{fence[0]}*[ ]*$")

        match = self.HTML_RE.match(line, start)
        tag = match.group(1).lstrip("/").lower() if match else ""
        if tag == "!--":
            end_re = self.COMMENT_END_RE
        elif tag in ("pre", "script", "style", "textarea"):
            end_re = self.RAW_TEXT_END_RE
        elif self.md.is_block_level(tag):
            end_re = self.BLANK_RE
        else:
            return None
        return None if end_re.match(line, start) else end_re


class _ListOrTableAfterTextProcessor(BlockProcessor):
    """Ends a paragraph where a list or a table starts on the next line.

    Python-Markdown only looks for a list or a table at the start of a block, so one that has no
    blank line before it would become part of the paragraph. CommonMark and GitHub do not need the
    blank line.

    A line that is also in `code_lines` stays in the paragraph, wherever it is in the document.
    """

    def __init__(self, parser: BlockParser, code_lines: set[str]):
        super().__init__(parser)
        self.code_lines = code_lines

    def test(self, parent: etree.Element, block: str) -> bool:
        return "\n" in block

    def run(self, parent: etree.Element, blocks: list[str]) -> bool:
        lines = blocks[0].split("\n")
        for i in range(1, len(lines)):
            # -- the first two lines of a table are enough to recognize it --
            processor = self._list_or_table_processor(parent, lines[i : i + 2])
            if processor is None:
                continue
            # -- Something else can still accept these lines, like a heading when "===" is next. By
            # -- stopping at the first such line, a long block is not tested again for each line.
            rest = "\n".join(lines[i:])
            if self._next_processor(parent, rest, blocks[0]) != processor:
                break
            # -- a list in the code of an item would become items of its own --
            code = self.code_lines.intersection(map(_bare_line, lines[i:]))
            if any(_LIST_ITEM_RE.match(line) for line in code):
                break
            self.parser.parseBlocks(parent, ["\n".join(lines[:i])])
            blocks[0] = rest
            return True
        # -- `False` leaves the block to the next processor, which makes it a paragraph --
        return False

    def _next_processor(
        self, parent: etree.Element, rest: str, block: str
    ) -> BlockProcessor | None:
        """The first processor to accept `rest`, of those that did not accept all of `block`.

        Some accept every block and only then look at it, like the one of `md_in_html`.
        """
        for processor in self.parser.blockprocessors:
            if processor.test(parent, rest) and not processor.test(parent, block):
                return processor
        return None

    def _list_or_table_processor(
        self, parent: etree.Element, lines: list[str]
    ) -> BlockProcessor | None:
        """The processor for the list or table that starts at the first of `lines`, if one does."""
        if _bare_line(lines[0]) in self.code_lines:
            return None
        names = ("ulist", "olist") if _LIST_START_RE.match(lines[0]) else ("table",)
        processors = self.parser.blockprocessors
        for name in names:
            # -- a caller's `extensions` can leave out tables or replace the list processors --
            if name in processors and processors[name].test(parent, "\n".join(lines)):
                return processors[name]
        return None


class _ListOrTableAfterTextExtension(Extension):
    """Recognizes a list or a table that has no blank line before it."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        code_lines: set[str] = set()
        # -- after line endings and tabs are normalized (30), before `fenced_code` (25) --
        md.preprocessors.register(_CodeLineFinder(md, code_lines), "code_line_finder", 26)
        # -- just before the paragraph processor (10) --
        md.parser.blockprocessors.register(
            _ListOrTableAfterTextProcessor(md.parser, code_lines), "list_or_table_after_text", 12
        )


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

    html = markdown.markdown(text, extensions=[*extensions, _ListOrTableAfterTextExtension()])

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
