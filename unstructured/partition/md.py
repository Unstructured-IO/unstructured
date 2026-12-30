from __future__ import annotations

import re
import xml.etree.ElementTree as etree
from html import escape, unescape
from typing import IO, Any, Optional

import markdown
from markdown.blockparser import BlockParser
from markdown.blockprocessors import BlockProcessor
from markdown.extensions import Extension
from markdown.postprocessors import Postprocessor
from markdown.preprocessors import Preprocessor
from markdown.treeprocessors import Treeprocessor
from markdown.util import AtomicString, code_escape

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
_LIST_START_RE = re.compile(r"[ ]{0,3}(?:[*+-]|1\.)[ ][*+ -]*[^*+ \n-]")
# -- what a list of plain text consists of --
_LIST_TAGS = {"ul", "ol", "li"}
# -- an item like "- [docs]: https://example.com", which defines a link and leaves no text --
_DEFINITION_RE = re.compile(r"^[ >*+\-\d.]*\[[^\[\]]*\]:", re.MULTILINE)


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

    def run(self, lines: list[str]) -> list[str]:
        self.code_lines.clear()
        # -- what the line is in, outermost first: 0 for a blockquote, otherwise the number of
        # -- columns a list item is indented by --
        containers: list[int] = []
        # -- matches the last line of the code or raw HTML that the line is in --
        end_re: re.Pattern[str] | None = None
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
                continue
            self.code_lines.add(_bare_line(line))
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
    because Python-Markdown would read the code as text, headings and more lists. That does not
    apply to an indented fence, which is a token by now, see `_IndentedFencePreprocessor`. A list
    or a table with a line that is also in `code_lines`, wherever in the document that is, stays in
    the paragraph too.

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

    def run(self, lines: list[str]) -> list[str]:
        """Update the raw HTML stash after Markdown extracts it."""
        blocks = self.md.htmlStash.rawHtmlBlocks
        for index, block in enumerate(blocks):
            if isinstance(block, str) and self._BLOCK.match(block):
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


class _RawHtmlAutolinksExtension(Extension):
    """Run autolink recovery immediately after Markdown stashes raw HTML."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        md.preprocessors.register(_RawHtmlAutolinks(md), "raw_html_autolinks", 19)


class _IndentedFencePreprocessor(Preprocessor):
    """Puts a one-line token in place of each fenced code block that `fenced_code` left behind.

    That extension only finds a fence at the start of a line, so the code in a list item, which is
    indented, would be read as Markdown. The token keeps the indentation of the fence, so
    Python-Markdown decides where it belongs, and `_IndentedFencePostprocessor` fills it in.
    """

    # -- "b" marks a token with a blank line added after it, which goes away with the token --
    TOKEN_RE = re.compile(r"\x02fence(?P<number>\d+)(?:\x03|b\x03\n?)")

    # -- a fence can follow a list marker on the same line --
    FENCE_RE = re.compile(r"([ ]*(?:(?:[*+-]|\d+\.)[ ]+)?)(?:(`{3,})[^`]*|(~{3,}).*)$")
    UNDERLINE_RE = re.compile(r"[ ]*(?:-+|=+)[ ]*$")

    def __init__(self, md: markdown.Markdown):
        super().__init__(md)
        self.blocks: list[tuple[int, list[str]]] = []  # -- the indentation and the lines --

    def run(self, lines: list[str]) -> list[str]:
        self.blocks = []
        out: list[str] = []
        block: list[str] = []  # -- the lines of the open code block --
        prefix = fence = ""

        for i, line in enumerate(lines):
            text = line.strip()
            indent = len(line) - len(line.lstrip(" "))

            if block:
                is_closing = len(text) >= len(fence) and not text.strip(fence[0])
                if is_closing and indent < len(prefix) + 4:
                    # -- without a blank line, the token would be read as a heading --
                    needs_blank = self.UNDERLINE_RE.match("".join(lines[i + 1 : i + 2]))
                    token = f"\x02fence{len(self.blocks)}{'b' if needs_blank else ''}\x03"
                    out += [prefix + token, ""] if needs_blank else [prefix + token]
                    self.blocks.append((len(prefix), [*block, line]))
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

    def as_text(self, match: re.Match[str]) -> str:
        """The lines that the token in `match` stands for, indented like the token."""
        width, block = self.blocks[int(match.group("number"))]
        text = match.string
        before = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
        indent = " " * len(unescape(before.rpartition(">")[2]))
        return f"\n{indent}".join([*(line[width:] for line in block[:-1]), block[-1].strip()])


class _RawHtmlFencePreprocessor(Preprocessor):
    """Puts the original lines back in raw HTML, which is not Markdown."""

    def __init__(self, md: markdown.Markdown, preprocessor: _IndentedFencePreprocessor):
        super().__init__(md)
        self.preprocessor = preprocessor

    def run(self, lines: list[str]) -> list[str]:
        def restore(match: re.Match[str]) -> str:
            indent, block = self.preprocessor.blocks[int(match.group("number"))]
            return "\n".join(block)[indent:]

        def restore_in_element(text: str | None) -> str | None:
            # -- the text of an element is escaped later, so the lines are stashed as raw HTML --
            if not text or "\x02fence" not in text:
                return text
            return AtomicString(
                self.preprocessor.TOKEN_RE.sub(lambda m: self.md.htmlStash.store(restore(m)), text)
            )

        stash = self.md.htmlStash.rawHtmlBlocks
        for i, html in enumerate(list(stash)):
            if isinstance(html, str):
                stash[i] = self.preprocessor.TOKEN_RE.sub(restore, html)
            # -- `md_in_html` also stores elements. Those with this attribute contain Markdown. --
            elif "markdown" not in html.attrib:
                for element in html.iter():
                    element.text = restore_in_element(element.text)
                    element.tail = restore_in_element(element.tail)
        return lines


class _CodeFenceTreeprocessor(Treeprocessor):
    """Puts the original lines back in code blocks, before an extension highlights the code."""

    def __init__(self, md: markdown.Markdown, preprocessor: _IndentedFencePreprocessor):
        super().__init__(md)
        self.preprocessor = preprocessor

    def run(self, root: etree.Element) -> None:
        def restore(match: re.Match[str]) -> str:
            return code_escape(self.preprocessor.as_text(match))

        for block in root.iter("pre"):
            for code in block.iter("code"):
                if code.text and "\x02fence" in code.text:
                    code.text = AtomicString(self.preprocessor.TOKEN_RE.sub(restore, code.text))


class _IndentedFencePostprocessor(Postprocessor):
    """Fills in the tokens of `_IndentedFencePreprocessor`.

    Raw HTML is still in the stash when this runs, so its tags and comments cannot be mistaken for
    those of the text around it.
    """

    TAG_OR_TOKEN_RE = re.compile(
        rf"<(/?)(pre|code)\b|{_IndentedFencePreprocessor.TOKEN_RE.pattern}", re.IGNORECASE
    )

    def __init__(self, md: markdown.Markdown, preprocessor: _IndentedFencePreprocessor):
        super().__init__(md)
        self.preprocessor = preprocessor

    def run(self, text: str) -> str:
        # -- extensions can stash rendered code or elements, with a token in them --
        stash = self.md.htmlStash.rawHtmlBlocks
        steps = self.md.postprocessors
        # -- a caller's `extensions` can remove or replace the `raw_html` step --
        if "raw_html" in steps and hasattr(steps["raw_html"], "stash_to_string"):
            stash_to_string: Any = getattr(steps["raw_html"], "stash_to_string")
            stash[:] = [self.fill_in(stash_to_string(html)) for html in stash]
        return self.fill_in(text)

    def fill_in(self, text: str) -> str:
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

            if literal:
                return escape(self.preprocessor.as_text(match))
            width, block = self.preprocessor.blocks[int(number)]
            code = "\n".join(line[width:] for line in block[1:-1])
            return f"<pre><code>{escape(code)}\n</code></pre>"

        return self.TAG_OR_TOKEN_RE.sub(replace, text)


class _IndentedFenceExtension(Extension):
    """Reads the fenced code blocks that `fenced_code` leaves behind, if that extension is used."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        if "fenced_code_block" not in md.preprocessors:
            return
        # -- right after `fenced_code` (25), so the fences it takes are already gone --
        fences = _IndentedFencePreprocessor(md)
        md.preprocessors.register(fences, "indented_fence", 24)
        # -- after `html_block` (20), which stashes the raw HTML, and before `raw_html_autolinks` --
        md.preprocessors.register(_RawHtmlFencePreprocessor(md, fences), "raw_html_fence", 19.5)
        # -- before `hilite` (30) of the `codehilite` extension --
        md.treeprocessors.register(_CodeFenceTreeprocessor(md, fences), "code_fence", 31)
        # -- before `raw_html` (30), which puts it back --
        md.postprocessors.register(_IndentedFencePostprocessor(md, fences), "indented_fence", 31)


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
            *extensions,
            _ListOrTableAfterTextExtension(),
            _IndentedFenceExtension(),
            _RawHtmlAutolinksExtension(),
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
