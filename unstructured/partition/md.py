from __future__ import annotations

import re
import xml.etree.ElementTree as etree
from collections import Counter
from html import escape
from typing import IO, Any, Optional

import markdown
from markdown.blockparser import BlockParser
from markdown.blockprocessors import BlockProcessor, ReferenceProcessor
from markdown.extensions import Extension
from markdown.preprocessors import Preprocessor
from markdown.util import HTML_PLACEHOLDER_RE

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


class _LinkReferenceProcessor(ReferenceProcessor):
    """Reads link definitions like `[id]: url`, but not footnotes like `[^1]: url`.

    Python-Markdown reads a footnote whose text is a single word or URL as a link definition, which
    removes that text from the document and turns each `[^1]` marker into a link.

    A footnote that is only an http(s) URL, or one followed by a title like `"Report"` or `(2024)`,
    has the URL wrapped in "<>", so that it is read as a link and the "_" or "*" in it are not read
    as emphasis.

    Such a footnote still ends its block, as a link definition does, so what follows it on the next
    line does not join the table, list or paragraph above. Several of them in a row stay together.
    """

    RE = re.compile(
        ReferenceProcessor.RE.pattern.replace(r"\[", r"\[(?!\^)", 1), ReferenceProcessor.RE.flags
    )
    URL_FOOTNOTE_RE = re.compile(
        r"^([ ]{0,3}\[\^[^\[\]]+\]:[ ]*(?:\n[ ]*)?)(https?://[^\s<>]+)"
        # -- like Python-Markdown, this lets a title contain the characters that enclose it --
        r"(?=(?:[ ]+(?:\".*\"|'.*'|\(.*\)))?[ ]*$)",
        re.IGNORECASE | re.MULTILINE,
    )

    def run(self, parent: etree.Element, blocks: list[str]) -> bool:
        # -- without a footnote, cost the same as a stock ReferenceProcessor --
        if "[^" not in blocks[0]:
            return super().run(parent, blocks)
        blocks[0] = block = self.URL_FOOTNOTE_RE.sub(r"\1<\2>", blocks[0])
        for match in ReferenceProcessor.RE.finditer(block):
            if not match[1].startswith("^"):
                continue
            start = match.end()
            while block.startswith("\n", start):
                start += 1
            # -- only another one-word or URL footnote stays in this block --
            after = ReferenceProcessor.RE.match(block, start)
            if after is not None and after[1].startswith("^"):
                continue
            if block[start:].strip():
                blocks[0:1] = [block[: match.end()].rstrip("\n"), block[start:]]
            break
        return super().run(parent, blocks)


class _KeepFootnotesExtension(Extension):
    """Leaves footnotes in the text as written, whatever their length.

    The `footnotes` extension of Python-Markdown is not used by default because it renders a marker
    as a bare superscript number, so the text of "grew 12%[^1]" would become "grew 12%1". It still
    applies when a caller asks for it because its block processor runs before this one.

    This comes before the caller's extensions, so one that registers or removes the "reference"
    processor still has the last word.
    """

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        md.parser.blockprocessors.register(_LinkReferenceProcessor(md.parser), "reference", 15)


# -- As in CommonMark, an item must have text and a numbered list must start at 1. A wrapped line
# -- that starts with a number, like "2024. It was", is then still part of its paragraph.
_LIST_START_RE = re.compile(r"[ ]{0,3}(?:[*+-]|1\.)[ ][*+ -]*[^*+ \n-]")
# -- what a list of plain text consists of --
_LIST_TAGS = {"ul", "ol", "li"}
# -- an item like "- [docs]: https://example.com", which defines a link and leaves no text. A
# -- footnote like "[^1]: Unaudited" stays in the text, so it is not one --
_DEFINITION_RE = re.compile(r"^[ >*+\-\d.]*\[(?!\^)[^\[\]]*\]:", re.MULTILINE)


def _bare_line(line: str) -> str:
    """`line` without its indentation and the markers of the blockquotes it is in."""
    return line.strip("> ")


class _CodeLineFinder(Preprocessor):
    """Collects the lines of code and raw HTML in the document.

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
    HTML_RE = re.compile(r"[ ]{0,3}<(!--|/?[a-zA-Z][a-zA-Z0-9]*(?![^\s/>]))")
    BLANK_RE = re.compile(r"[ ]*$")

    def __init__(self, md: markdown.Markdown, code_lines: set[str]):
        super().__init__(md)
        self.code_lines = code_lines
        # -- the first line of each code fence, and the lines after it up to its end --
        self.fences: list[tuple[str, set[str]]] = []

    def run(self, lines: list[str]) -> list[str]:
        self.code_lines.clear()
        self.fences.clear()
        # -- what the line is in, outermost first: 0 for a blockquote, otherwise the number of
        # -- columns a list item is indented by --
        containers: list[int] = []
        # -- matches the last line of the code or raw HTML that the line is in --
        end_re: re.Pattern[str] | None = None
        fence_lines: set[str] = set()
        is_after_blank = False

        for line in lines:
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
                if end_re is not None:
                    self.code_lines.add(_bare_line(line))
                    fence_lines = set()
                    if self.FENCE_RE.match(line, start):
                        self.fences.append((_bare_line(line[start:]), fence_lines))
                continue
            self.code_lines.add(_bare_line(line))
            fence_lines.add(_bare_line(line))
            if end_re.match(line, start):
                end_re = None

        return lines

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
        if tag in ("!--", "pre", "script", "style", "textarea"):
            # -- an end tag can have more in it, like "</script >" --
            end = "-->" if tag == "!--" else rf"</{tag}(?:[\s/>]|$)"
            end_re = re.compile(f".*{end}", re.IGNORECASE)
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

    Only a table or a plain list ends the paragraph. A list with code in it stays in the paragraph,
    because Python-Markdown would read the code as text, headings and more lists. So does a list or
    a table with a line that is also in `code_lines`, wherever in the document that is.

    What comes after the list or the table is read as it would be after the paragraph.
    """

    def __init__(self, parser: BlockParser, code_lines: set[str]):
        super().__init__(parser)
        self.code_lines = code_lines

    def test(self, parent: etree.Element, block: str) -> bool:
        # -- text in a list item or a definition is left to Python-Markdown --
        return "\n" in block and parent.tag not in ("ul", "ol", "li", "dd")

    def run(self, parent: etree.Element, blocks: list[str]) -> bool:
        lines = blocks[0].split("\n")
        for start in range(1, len(lines)):
            # -- the first two lines of a table are enough to recognize it --
            processor = self._list_or_table_processor(parent, "\n".join(lines[start : start + 2]))
            if processor is not None:
                break
        else:
            # -- this leaves the block to the next processor, which makes it a paragraph --
            return False

        if not self.code_lines.isdisjoint(map(_bare_line, lines[start:])):
            return False

        rest = "\n".join(lines[start:])
        if _DEFINITION_RE.search(rest) or not processor.test(parent, rest):
            return False
        found = etree.Element("div")
        processor.run(found, [rest])
        # -- a list processor from a caller's `extensions` can refuse the list after all --
        if len(found) != 1:
            return False
        # -- a line like "===" makes the item before it a heading --
        if found[0].tag != "table" and any(e.tag not in _LIST_TAGS for e in found[0].iter()):
            return False

        self.parser.parseBlocks(parent, ["\n".join(lines[:start])])
        parent.append(found[0])
        # -- An indented block is code after a paragraph, but after a list it is part of an item.
        # -- With an empty paragraph here, the rest is read as it would be without the split.
        etree.SubElement(parent, "p").text = ""
        del blocks[0]
        return True

    def _list_or_table_processor(self, parent: etree.Element, block: str) -> BlockProcessor | None:
        """The processor for the list or table that `block` starts with, if it does."""
        names = ("ulist", "olist") if _LIST_START_RE.match(block) else ("table",)
        processors = self.parser.blockprocessors
        for name in names:
            # -- a caller's `extensions` can leave out tables or replace the list processors --
            if name in processors and processors[name].test(parent, block):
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


class _MarkdownInHtmlBlocks(Preprocessor):
    """Reads the Markdown between the tags of a `<div>`, `<details>` or similar container.

    Python-Markdown keeps a raw HTML block as it is up to its end tag, so the "# Title" of a
    centered README header or a table in a collapsible section would stay literal text. As in
    CommonMark and on GitHub, the raw HTML ends at the first blank line here, and Markdown follows.

    The preprocessor that extracts raw HTML runs again on what is between the tags, so raw HTML in
    there is found the same way. This repeats for a container in a container.

    A container with content that could get worse when read as Markdown is left as it is.
    """

    _START = re.compile(r"<(blockquote|center|details|div|section)(?=[\s>])", re.IGNORECASE)
    _BLANK_LINE = re.compile(r"\n[ ]*\n")
    _TAG = re.compile(r"<(/?)([a-z][a-z0-9]*)", re.IGNORECASE)
    # -- Content that is left as it is, because reading it as Markdown could make it worse: HTML
    # -- that is indented like code, and a code fence that `fenced_code` did not recognize.
    _KEEP_RAW = re.compile(
        r"\A(?:[ ]*\n)*[ ]{4}|^[ ]*\n[ ]{4,}<|^[ >*+\-\d.)]*(?:`{3}|~{3})", re.MULTILINE
    )
    _FENCE = re.compile(r"`{3}|~{3}")
    # -- each level reads the text in it once more, so deeper containers are left as they are --
    _MAX_DEPTH = 8

    def __init__(self, md: markdown.Markdown, extracted: set[int]):
        super().__init__(md)
        # -- the indexes in the stash of the raw HTML that was found in a container --
        self.extracted = extracted
        # -- the lines in the code fences that `fenced_code` left in place --
        self.fenced_lines: set[str] = set()

    def run(self, lines: list[str]) -> list[str]:
        """Replace the placeholder of each container with its tags and the Markdown in it."""
        self.extracted.clear()
        # -- a caller's `extensions` can leave out raw HTML --
        if "html_block" not in self.md.preprocessors:
            return lines
        # -- the first line of a fence is only still there when `fenced_code` left it in place --
        left = {line[m.start() :].strip() for line in lines if (m := self._FENCE.search(line))}
        fences = self.md.preprocessors["code_line_finder"].fences
        self.fenced_lines = set().union(*(code for first, code in fences if first in left))
        return self._expand(lines, 1)

    def _expand(self, lines: list[str], depth: int) -> list[str]:
        """`lines` with each container in them opened, down to the maximum depth."""
        stash = self.md.htmlStash
        expanded: list[str] = []
        for line in lines:
            placeholder = HTML_PLACEHOLDER_RE.fullmatch(line)
            index = int(placeholder[1]) if placeholder else stash.html_counter
            block = stash.rawHtmlBlocks[index] if index < stash.html_counter else None
            parts = self._split(block) if isinstance(block, str) else None
            if parts is None:
                expanded.append(line)
                continue
            head, content, end_tag = parts
            stash.rawHtmlBlocks[index] = head
            first = stash.html_counter
            content_lines = self.md.preprocessors["html_block"].run(content.split("\n"))
            self.extracted.update(range(first, stash.html_counter))
            if depth < self._MAX_DEPTH:
                content_lines = self._expand(content_lines, depth + 1)
            expanded += [line, "", *content_lines, "", stash.store(end_tag), ""]
        return expanded

    def _split(self, block: str) -> tuple[str, str, str] | None:
        """The raw HTML that starts `block`, the Markdown after it and the end tag.

        `None` when `block` is not a container with Markdown in it.
        """
        start = self._START.match(block)
        blank_line = self._BLANK_LINE.search(block) if start else None
        if start is None or blank_line is None:
            return None
        end = block.rfind("</")
        end_tag = block[end:].rstrip()
        if end < blank_line.end() or end_tag.lower() != f"</{start[1].lower()}>":
            return None
        head, content = block[: blank_line.start()], block[blank_line.end() : end]
        if self._KEEP_RAW.search(content) or self._has_open_block(head[start.end() :]):
            return None
        # -- the container is in a code fence, so it is code --
        if self.fenced_lines and self.fenced_lines.issuperset(
            map(_bare_line, block.rstrip().split("\n"))
        ):
            return None
        # -- the blank line is in a comment or a tag, and the HTML goes on after it --
        if head.rfind("<!--") > head.rfind("-->") or head.rfind("<") > head.rfind(">"):
            return None
        return head, content, end_tag

    def _has_open_block(self, html: str) -> bool:
        """True when a block in `html`, like a `<table>`, goes on after it."""
        balance: Counter[str] = Counter()
        for slash, name in self._TAG.findall(html):
            if self.md.is_block_level(name.lower()) and name.lower() != "hr":
                balance[name.lower()] += -1 if slash else 1
        return any(balance.values())


class _MarkdownInHtmlBlocksExtension(Extension):
    """Read the Markdown in raw HTML containers, and recover the autolinks in the HTML left."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        extracted: set[int] = set()
        # -- after `html_block` (20) --
        md.preprocessors.register(
            _MarkdownInHtmlBlocks(md, extracted), "markdown_in_html_blocks", 19.5
        )
        md.preprocessors.register(_RawHtmlAutolinks(md, extracted), "raw_html_autolinks", 19)


class _RawHtmlAutolinks(Preprocessor):
    """Render autolinks in raw Markdown blocks that bypass inline parsing."""

    _BLOCK = re.compile(r"<(?:details|div|section|blockquote)(?=[\s>])", re.IGNORECASE)
    _ATTRIBUTES = r"""(?:"[^"]*"|'[^']*'|[^'"<>])*>"""
    _FENCE_PREFIX = r"^ {0,3}(?:> {0,3})*"
    _TOKENS = re.compile(
        r"<!--.*?(?:--!?>|\Z)|<!\[CDATA\[.*?(?:\]\]>|\Z)|<\?.*?(?:\?>|\Z)"
        rf"|<plaintext(?=[\s>]){_ATTRIBUTES}.*\Z"
        r"|<(?P<literal>script|style|textarea|xmp|iframe|noembed|noframes|title)"
        rf"(?=[\s>]){_ATTRIBUTES}"
        r".*?(?:</(?P=literal)\s*>|\Z)"
        rf"|{_FENCE_PREFIX}(?P<fence>`{{3,}}(?!`)|~{{3,}}(?!~))(?=[^\n]*\n)"
        r"|(?<![\\`])(?P<ticks>`+)|\\\\"
        r"|(?P<escaped>\\)?<(?:(?P<url>(?:https?|ftps?)://[^\s<>]+)|(?:mailto:)?"
        r"(?P<email>[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9][a-z0-9.-]*))>"
        rf"|<(?P<closing>/?)(?P<tag>[a-z][\w:.-]*)(?=[\s/>]){_ATTRIBUTES}|<![a-z]{_ATTRIBUTES}",
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )

    def __init__(self, md: markdown.Markdown, extracted: set[int] | None = None):
        super().__init__(md)
        # -- raw HTML from a container, where autolinks are recovered whatever the tag is --
        self.extracted = set() if extracted is None else extracted

    def run(self, lines: list[str]) -> list[str]:
        """Update the raw HTML stash after Markdown extracts it."""
        blocks = self.md.htmlStash.rawHtmlBlocks
        for index, block in enumerate(blocks):
            if isinstance(block, str) and (index in self.extracted or self._BLOCK.match(block)):
                blocks[index] = self._recover(block)
        return lines

    def _recover(self, block: str) -> str:
        """Skip code spans and protected HTML while preserving the original markup."""
        protected: list[str] = []
        previous: dict[int, int] = {}
        ends: dict[int, int] = {}
        candidates: list[re.Match[str]] = []
        line_start = scanned = fence_end = 0

        # Track HTML inside code spans and fences, but skip links and backticks inside fences.
        for match in self._TOKENS.finditer(block):
            if name := match["tag"]:
                tag = name.lower()
                if tag in {"a", "code", "pre", "kbd", "samp"}:
                    if not match["closing"]:
                        protected.append(tag)
                    elif protected and protected[-1] == tag:
                        protected.pop()
            elif match.start() < fence_end:
                continue
            elif fence := match["fence"]:
                closing = re.compile(
                    rf"{self._FENCE_PREFIX}{fence[0]}{{{len(fence)},}} *$", re.MULTILINE
                )
                end = closing.search(block, match.end())
                fence_end = end.end() if end else len(block)
            elif (ticks := match["ticks"]) and (not protected or protected == ["a"]):
                width = len(ticks)
                if width in previous:
                    ends[previous[width]] = match.end()
                previous[width] = match.start()
                candidates.append(match)
            elif not protected and not match["escaped"] and (match["email"] or match["url"]):
                newline = block.rfind("\n", scanned, match.start())
                scanned = match.end()
                if newline != -1:
                    line_start = newline + 1
                if not block.startswith("    ", line_start):
                    candidates.append(match)

        parts: list[str] = []
        start = code_end = 0
        for match in candidates:
            if match.start() < code_end:
                continue
            if match["ticks"]:
                code_end = ends.get(match.start(), match.end())
            else:
                parts.append(block[start : match.start()])
                parts.append(self._render_link(match))
                start = match.end()

        return "".join(parts) + block[start:]

    @staticmethod
    def _render_link(match: re.Match[str]) -> str:
        """Keep all tokens except standalone autolinks exactly as written."""
        if email := match.group("email"):
            text, href = email, f"mailto:{email}"
        elif url := match.group("url"):
            text = href = url
        else:
            return match[0]
        return f'<a href="{escape(href)}">{escape(text, quote=False)}</a>'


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
    headers: dict[str, str] = {},
    ssl_verify: bool = True,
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
    headers
        The HTTP headers to be used in the HTTP request when `url` is specified.
    ssl_verify
        If False, SSL verification is disabled in the HTTP request when `url` is specified.

    Other keyword arguments are forwarded to ``partition_html``. In addition, ``extensions`` may be
    passed to ``markdown.markdown()`` as a list of registered extension names (``str``) and/or
    configured ``markdown.extensions.Extension`` instances. The default is
    ``["tables", "fenced_code"]``. Pass e.g. ``extensions=["tables"]`` if you need the legacy
    behavior where ``#`` inside unfenced content is parsed as a heading (see #4006).

    Email and URL autolinks in raw ``details``, ``div``, ``section``, and ``blockquote`` blocks
    are extracted as visible text and links.

    As on GitHub, what follows a blank line in a raw ``details``, ``div``, ``section``, ``center``
    or ``blockquote`` block is read as Markdown.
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
        response = safe_get(url, headers=headers, verify=ssl_verify)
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

    html = markdown.markdown(
        text,
        extensions=[
            _KeepFootnotesExtension(),
            *extensions,
            _ListOrTableAfterTextExtension(),
            _MarkdownInHtmlBlocksExtension(),
        ],
    )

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
