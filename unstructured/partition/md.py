from __future__ import annotations

import re
import xml.etree.ElementTree as etree
from html import escape
from typing import IO, Any, NamedTuple, Optional

import markdown
from markdown import util
from markdown.blockparser import BlockParser
from markdown.blockprocessors import BlockProcessor, OListProcessor, ReferenceProcessor
from markdown.extensions import Extension
from markdown.extensions.tables import TableProcessor
from markdown.inlinepatterns import InlineProcessor
from markdown.preprocessors import Preprocessor

from unstructured.documents.elements import Element
from unstructured.file_utils.encoding import read_response_text, read_txt_file
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.partition.html import partition_html
from unstructured.partition.text_type import is_bulleted_text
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


class _ParenthesisListProcessor(OListProcessor):
    """Reads a numbered list with ")" after each number, like `1) Wash`.

    CommonMark and GitHub accept this as well as `1.`, but Python-Markdown only knows `1.`.
    """

    def __init__(self, parser: BlockParser):
        super().__init__(parser)
        self.RE = re.compile(self.RE.pattern.replace(r"\d+\.", r"\d+\)"))
        self.CHILD_RE = re.compile(self.CHILD_RE.pattern.replace(r"\d+\.", r"\d+\)"))

    def run(self, parent: etree.Element, blocks: list[str]) -> None:
        # -- A dot list can be nested only at or beyond the item's content column.
        # -- Tables need their own block even when aligned with the item's text.
        lines = blocks[0].split("\n")
        processors = self.parser.blockprocessors
        splitter = processors["list_or_table_after_text"]
        content_indent = 0
        for i, line in enumerate(lines):
            if marker := self.RE.match(line):
                if not content_indent or len(line) - len(line.lstrip(" ")) < content_indent:
                    content_indent = marker.start(1)
                continue
            indent = len(line) - len(line.lstrip(" "))
            is_dot_list = (
                "olist" in processors and indent < content_indent and line.startswith("1. ", indent)
            )
            is_table = (
                "table" in processors
                and "|" in line
                and processors["table"].test(parent, "\n".join(lines[i : i + 2]))
            )
            if not (is_dot_list or is_table):
                continue
            rest = lines[i:]
            if not splitter.can_split(rest):
                break
            # -- Stop the table before a sibling item, while its indentation is still intact.
            if is_table:
                # -- Even a table with outer pipes on its header can omit them on body rows.
                for j, row in enumerate(rest[2:], start=2):
                    if "|" in row:
                        continue
                    if self.RE.match(row) and len(row) - len(row.lstrip(" ")) < content_indent:
                        blocks.insert(1, "\n".join(rest[j:]))
                        rest = rest[:j]
                        break
            # -- Four spaces would turn the new block into indented code.
            if indent >= self.tab_length:
                rest = [row.removeprefix(" " * indent) for row in rest]
            blocks[:1] = ["\n".join(lines[:i]), "\n".join(rest)]
            break
        super().run(parent, blocks)

    def get_items(self, block: str) -> list[str]:
        # -- Python-Markdown accepts up to three spaces before a sibling marker. In
        # -- "1) text", three spaces already line up with the text. Use the parser's
        # -- nested indentation there so only "1)" can start a list within the item.
        lines = block.split("\n")
        content_indent = 0
        nested_indent = 0
        for i, line in enumerate(lines):
            # -- Shift the whole nested item, not just its marker. The nested processor
            # -- removes one tab before measuring the indentation of wrapped lines.
            if nested_indent and line.startswith(" " * nested_indent):
                lines[i] = " " * (self.tab_length - nested_indent) + line
                continue
            nested_indent = 0
            if 0 < content_indent < self.tab_length and line.startswith(
                " " * content_indent + "1. "
            ):
                nested_indent = content_indent
                lines[i] = " " * (self.tab_length - nested_indent) + line
                continue
            marker = self.CHILD_RE.match(line)
            if not marker:
                continue
            if content_indent and marker.start(1) >= content_indent and marker.group(2):
                if marker.group(2) == "1)":
                    nested_indent = marker.start(1)
                lines[i] = " " * self.tab_length + line[marker.start(1) :]
            else:
                content_indent = marker.start(3)
        return super().get_items("\n".join(lines))


class _ParenthesisListExtension(Extension):
    """Recognizes a numbered list that has ")" after each number, also one inside another list.

    This comes before the caller's extensions, so one that replaces the list processors still has
    the last word.
    """

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        processors = md.parser.blockprocessors
        # -- between the ones for `1.` (40) and for bullets (30) --
        processors.register(_ParenthesisListProcessor(md.parser), "parenthesis_olist", 35)
        for name in ("olist", "ulist", "parenthesis_olist"):
            # -- Where a list in an item starts. It must start at 1, so that a wrapped line of the
            # -- item, like "2024) and later", stays part of its text.
            indent_re = processors[name].INDENT_RE
            processors[name].INDENT_RE = re.compile(
                indent_re.pattern.replace(r"(\d+\.)", r"(\d+\.|1\))")
            )


# -- As in CommonMark, an item must have text and a numbered list must start at 1. A wrapped line
# -- that starts with a number, like "2024. It was", is then still part of its paragraph.
_LIST_START_RE = re.compile(r"[ ]{0,3}(?:[*+-]|1[.)])[ ][*+ -]*[^*+ \n-]")
# -- what a list of plain text consists of --
_LIST_TAGS = {"ul", "ol", "li"}
# -- an item like "- [docs]: https://example.com", which defines a link and leaves no text. A
# -- footnote like "[^1]: Unaudited" stays in the text, so it is not one --
_DEFINITION_RE = re.compile(r"^[ >*+\-\d.)]*\[(?!\^)[^\[\]]*\]:", re.MULTILINE)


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
        self.code_lines.update(_bare_line(lines[i]) for i in self.code_indices(lines))
        return lines

    def code_indices(
        self,
        lines: list[str],
        fence_body: dict[int, int] | None = None,
        block_starts: dict[int, int] | None = None,
    ) -> set[int]:
        indices: set[int] = set()
        # -- what the line is in, outermost first: 0 for a blockquote, otherwise the number of
        # -- columns a list item is indented by --
        containers: list[int] = []
        # -- matches the last line of the code or raw HTML that the line is in --
        end_re: re.Pattern[str] | None = None
        block_start = -1
        in_fence = False
        is_after_blank = False

        for i, line in enumerate(lines):
            if not line and is_after_blank:
                # -- only the first of several blank lines can end a blockquote --
                # -- keep all blank lines in an open protected block so its indentation is
                # -- preserved across the entire block --
                if end_re is not None:
                    indices.add(i)
                continue
            is_after_blank = not line

            depth, start = self._match_containers(line, containers)
            if depth < len(containers):
                del containers[depth:]
                end_re = None

            if end_re is None:
                start = self._add_containers(line, start, containers)
                end_re = self._find_end(line, start)
                in_fence = end_re is not None and self.FENCE_RE.match(line, start) is not None
                if end_re is not None:
                    indices.add(i)
                    if block_starts is not None:
                        block_start = i
                        block_starts[i] = i
                continue
            indices.add(i)
            if end_re.match(line, start):
                if in_fence and block_starts is not None:
                    block_starts[block_start] = i
                end_re = None
            elif in_fence and fence_body is not None:
                # Record where the code starts, after list and quote markers.
                fence_body[i] = start

        return indices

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


class _OpenItem(NamedTuple):
    marker: int
    content: int
    number: int | None


class _NestedListIndenter(Preprocessor):
    """Indents what is inside a list item by four spaces for each list it is in.

    In CommonMark, and on GitHub, a line belongs to a list item when it is indented as far as the
    text of that item, which is two spaces for `- ` and three for `1. `. Python-Markdown needs four
    spaces, so it reads a list that is nested by less as a part of the outer list.

    Only the indentation of lines inside an item changes, and only when it is too small. Lines in
    `code_lines` stay as they are.
    """

    ITEM_RE = re.compile(r"(?:[*+-]|(?P<number>\d{1,9})\.)(?P<space>[ ]+)(?=[^ ])")
    # -- a line like "* * *", which is not a list in a list --
    BREAK_RE = re.compile(r"([*_-])(?:[ ]*\1){2,}[ ]*$")

    def __init__(self, md: markdown.Markdown, finder: _CodeLineFinder):
        super().__init__(md)
        self.finder = finder

    def run(self, lines: list[str]) -> list[str]:
        # -- Fences and HTML may have been replaced since the first pass. Match
        # -- by position here, so identical text outside a fence can still nest.
        fence_body: dict[int, int] = {}
        block_starts: dict[int, int] = {}
        code_indices = self.finder.code_indices(lines, fence_body, block_starts)
        items: list[_OpenItem] = []
        is_after_blank = True
        previous_was_item = False
        previous_was_boundary = False
        in_quote = False
        refused_list = False
        block_end = last_code = -1
        # -- how far to move the lines of the indented code block that the line is in --
        code_shift: int | None = None
        is_moved = False
        # -- whether it is in a paragraph after the first one of an item, and that one was moved --
        is_moved_text = False
        # -- the indentation of the first line since the last blank one, if that line was moved --
        block_indent = 0
        indented: list[str] = []

        table_shift = table_end = rows_end = 0
        last_unbordered = -1
        row_indent = ""
        protected_shift = 0
        literal_end = -1
        processors = self.md.parser.blockprocessors
        for i, line in enumerate(lines):
            if i <= literal_end:
                continue
            if i < table_end:
                indented.append(" " * table_shift + line)
                continue
            if i == table_end and table_shift and line.strip():
                indented.append("")
                is_after_blank = True
            text = line.lstrip(" ")
            column = len(line) - len(text)
            # Adjacent fences can have different owners. End the moved block before
            # Python-Markdown consumes the next line as a lazy continuation of it.
            if protected_shift and (i not in code_indices or i in block_starts):
                if text and not is_after_blank:
                    indented.append("")
                    is_after_blank = True
                protected_shift = 0
            # A moved item, like a moved paragraph, can absorb an outer block.
            after_shift = not is_after_blank and (block_indent > 0 or is_moved_text)
            item_table = bool(items and is_moved_text and column == items[-1].content)
            # A table consumes every row up to the blank, even a row starting with "- ".
            if (
                "|" in line
                and (column < 4 or item_table)
                and i + 1 < len(lines)
                and i not in code_indices
                and "table" in processors
                and lines[i + 1].strip()
                and (not item_table or lines[i + 1].startswith(" " * column))
            ):
                # Only single-column tables require a pipe border on every body row.
                # Scan the block once and represent any offending suffix by one plain
                # row, rather than joining the whole suffix for every possible header.
                # A dedented line ends an item table and cannot invalidate its borders.
                indent = " " * column if item_table else ""
                if i >= rows_end or indent != row_indent:
                    row_indent = indent
                    last_unbordered = -1
                    rows_end = i
                    while (
                        rows_end < len(lines)
                        and lines[rows_end].startswith(indent)
                        and (row := lines[rows_end].strip(" "))
                    ):
                        if not row.startswith("|") and not TableProcessor.RE_END_BORDER.search(row):
                            last_unbordered = rows_end
                        rows_end += 1
                sample = line + "\n" + lines[i + 1]
                if item_table:
                    sample = text + "\n" + lines[i + 1][column:]
                if last_unbordered > i + 1:
                    sample += "\nx"
                if processors["table"].test(etree.Element("div"), sample):
                    table_shift = 0
                    if item_table:
                        # Keep the table with its paragraph, not in the paragraph.
                        table_shift = max(0, 4 * len(items) - column)
                        table_end = rows_end
                        indented.extend(["", " " * table_shift + line])
                        is_moved_text = False
                        continue
                    if after_shift and column == 0:
                        indented.append("")
                    table_end = rows_end
                    items.clear()
                    code_shift = None
                    indented.append(line)
                    continue

            # The HTML preprocessor leaves the original indentation on a separate line.
            placeholder = markdown.util.HTML_PLACEHOLDER_RE.fullmatch(line)
            if placeholder and items and i and lines[i - 1] and not lines[i - 1].strip():
                indented[-1] = ""
                column = len(lines[i - 1])
                line = " " * column + line
            if text and (i in code_indices or placeholder):
                if i in block_starts or placeholder:
                    leaves_item = bool(items) and column < items[-1].content
                    while items and column < items[-1].content:
                        items.pop()
                    protected_shift = max(0, 4 * len(items) - column)
                    if not is_after_blank and (protected_shift or (after_shift and leaves_item)):
                        indented.append("")
                if protected_shift:
                    # After stripping the list indentation, the block parser would read
                    # comments and underlines as headings. Keep the moved fence body literal.
                    # Strip only the quote levels on the opening fence. Additional
                    # markers on a body line are literal code.
                    opening = column
                    while match := self.finder.QUOTE_RE.match(line, opening):
                        opening = match.end()
                    if block_starts.get(i, i) > i and re.fullmatch(
                        r"`{3,}[ ]*|~{3,}[ ]*", line[opening:]
                    ):
                        # Bare fences otherwise become inline code, losing single-character
                        # snippets when the HTML partitioner discards short paragraphs.
                        literal_end = block_starts[i]
                        body = "\n".join(
                            row[fence_body.get(j, 0) :]
                            if opening > column
                            else row[min(column, len(row) - len(row.lstrip(" "))) :]
                            for j, row in enumerate(lines[i + 1 : literal_end], i + 1)
                        )
                        html = f"<pre><code>{escape(body, quote=False)}</code></pre>"
                        line = line[:opening] + self.md.htmlStash.store(html)
                    elif i in fence_body:
                        # A new paragraph starting with a bullet would still be classified as
                        # a list item by partition_html. Keep it with the preceding code.
                        if is_after_blank and is_bulleted_text(text):
                            while indented and not indented[-1].strip():
                                indented.pop()
                        start = max(column, fence_body[i])
                        line = line[:start] + self.md.htmlStash.store(
                            escape(line[start:], quote=False)
                        )
                    line = " " * protected_shift + line
                    column += protected_shift
                    code_shift = None
            # -- A quoted fence also starts a quote, even though we leave its lines alone.
            if self.finder.QUOTE_RE.match(line):
                in_quote = True
            elif not text:
                in_quote = False
            if not text or i in code_indices or placeholder:
                if text and column < 4 * len(items):
                    # -- Python-Markdown reads this line outside of the list, which ends the list --
                    items.clear()
                is_after_blank = not text
                previous_was_item = False
                previous_was_boundary = bool(text)
                refused_list = False
                is_moved_text = bool(text and protected_shift)
                indented.append(line)
                continue

            is_rule = self.BREAK_RE.match(text) is not None
            is_underline = (
                column == 0 and not is_after_blank and re.fullmatch(r"[=-]+[ ]*", text) is not None
            )
            boundary = (
                (column == 0 and text.startswith("#"))
                or is_underline
                or is_rule
                or re.match(r"#{1,6}(?: |$)|>", text)
            )
            # A blank inserted before a nested item separates it for Python-Markdown,
            # but does not make it the first line of a heading in the source.
            after_inserted_blank = (
                is_underline and i >= 2 and lines[i - 2].strip() != "" and not indented[-2].strip()
            )
            is_shifted_setext = after_shift and is_underline and i >= 2 and not lines[i - 2].strip()
            if after_inserted_blank or (
                after_shift
                and column == 0
                and (text.startswith(("#", ">")) or (is_rule and not is_shifted_setext))
            ):
                indented.append("")
                is_after_blank = True
            if boundary:
                refused_list = False
                # -- Python-Markdown only recognizes hash headings at column zero.
                if is_rule or (column == 0 and not text.startswith(">")):
                    in_quote = False
            # -- Without a blank line, Python-Markdown keeps a lazy continuation in the
            # -- blockquote. It cannot parent the next block outside the quote.
            item = None if boundary or in_quote else self.ITEM_RE.match(text)
            number = int(item["number"]) if item and item["number"] is not None else None
            # -- Only a sibling of an ordered item can continue with e.g. "2.".
            # -- Otherwise a wrapped year would lose its digits to list numbering.
            if item and not is_after_blank:
                starts_list = bool(items) or bool(_LIST_START_RE.match(line))
                if number is not None and not text.startswith("1. "):
                    # -- a moved paragraph followed by a nonsequential number can be a wrapped
                    # -- sentence; do not insert a blank line that would turn it into a list item.
                    starts_list = any(
                        entry.marker == column
                        and entry.number is not None
                        and (not is_moved_text or number == entry.number + 1)
                        for entry in items
                    )
                if (
                    not items
                    and not previous_was_boundary
                    and starts_list
                    and self.finder.code_lines
                ):
                    # -- The after-text splitter refuses a suffix containing a code line.
                    # -- Cache the last such line up to the next blank, even across headings.
                    if i >= block_end:
                        block_end = i
                        while block_end < len(lines) and lines[block_end].strip():
                            if _bare_line(lines[block_end]) in self.finder.code_lines:
                                last_code = block_end
                            block_end += 1
                    # -- Once refused, subsequent markers in the same paragraph stay text.
                    refused_list = refused_list or i <= last_code
                    starts_list = not refused_list
                if not starts_list:
                    item = None
            is_sibling = False
            if item or is_after_blank or boundary:
                while items and column < items[-1].content:
                    previous = items.pop()
                    is_sibling = item is not None and previous.marker == column

            needed = 4 * len(items)
            if (
                items
                and not is_sibling
                and column >= items[-1].content + 4
                and (is_after_blank or code_shift is not None)
            ):
                if code_shift is None:
                    code_shift = max(0, needed + 4 - column)
                indented.append(" " * code_shift + line)
            else:
                if (
                    item
                    and not is_after_blank
                    and (code_shift is not None or is_moved_text or needed < block_indent)
                ):
                    # -- Separate the item from the preceding code, paragraph or deeper list. --
                    indented.append("")
                    is_after_blank = True
                code_shift = None
                if (
                    is_rule
                    and column < needed
                    and not is_after_blank
                    and (previous_was_item or not is_moved)
                ):
                    # -- Start a block inside the item so the rule and what follows move together.
                    # -- Keep a setext underline attached to an already moved paragraph.
                    indented.append("")
                    is_after_blank = True
                # -- a line that goes on with a paragraph is moved only when its paragraph is --
                is_moved = (
                    bool(items)
                    and items[-1].content <= column < needed
                    and (item is not None or is_after_blank or is_moved)
                )
                # -- A lazy or already-indented continuation is still part of the paragraph
                # -- that moved. Separate its next item even if the last line did not move.
                if item or boundary:
                    is_moved_text = False
                elif is_after_blank:
                    is_moved_text = is_moved
                if is_after_blank:
                    block_indent = needed if is_moved or is_sibling else 0
                if is_moved:
                    shift = needed - column
                    if text.startswith("#") and not re.match(r"#{1,6}(?: |$)", text):
                        # -- One extra space keeps literal hashes out of the heading processor,
                        # -- including within a wrapped inline-code span.
                        shift += 1
                    line = " " * shift + line
                indented.append(line)
                # -- Without a blank, a marker in the next four-column band can start a
                # -- nested list. Remember its column so a loose sibling is not treated as code.
                if item and column < needed + 4:
                    # -- after more than four spaces, the item starts with indented code --
                    space = len(item["space"])
                    content = column + item.end() - (space - 1 if space > 4 else 0)
                    items.append(_OpenItem(column, content, number))
            is_after_blank = False
            previous_was_item = item is not None
            previous_was_boundary = bool(boundary)

            # Keep the underline attached, but separate the following outer text.
            if (
                is_shifted_setext
                and i + 1 < len(lines)
                and lines[i + 1].strip()
                and not lines[i + 1].startswith("    ")
            ):
                indented.append("")
                is_after_blank = True

        return indented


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

    def can_split(self, lines: list[str]) -> bool:
        return self.code_lines.isdisjoint(map(_bare_line, lines)) and not _DEFINITION_RE.search(
            "\n".join(lines)
        )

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

        if not self.can_split(lines[start:]):
            return False

        rest = "\n".join(lines[start:])
        if not processor.test(parent, rest):
            return False
        found = etree.Element("div")
        remaining = [rest]
        processor.run(found, remaining)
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
        blocks[:1] = remaining if isinstance(processor, _ParenthesisListProcessor) else []
        return True

    def _list_or_table_processor(self, parent: etree.Element, block: str) -> BlockProcessor | None:
        """The processor for the list or table that `block` starts with, if it does."""
        names = (
            ("ulist", "olist", "parenthesis_olist") if _LIST_START_RE.match(block) else ("table",)
        )
        processors = self.parser.blockprocessors
        for name in names:
            # -- a caller's `extensions` can leave out tables or replace the list processors --
            if name in processors and processors[name].test(parent, block):
                return processors[name]
        return None


class _ListOrTableAfterTextExtension(Extension):
    """Recognizes a list or a table that has no blank line before it, and a list in a list."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        code_lines: set[str] = set()
        # -- after line endings and tabs are normalized (30), before `fenced_code` (25) --
        finder = _CodeLineFinder(md, code_lines)
        md.preprocessors.register(finder, "code_line_finder", 26)
        # -- after `fenced_code` (25) and raw HTML (20) took their lines out of the document --
        md.preprocessors.register(_NestedListIndenter(md, finder), "nested_list_indenter", 15)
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


class _StrikethroughProcessor(InlineProcessor):
    """Keep literal tildes in bare URLs and beside hard line breaks."""

    URL_PREFIX = re.compile(r"\b(?:https?://|www\.)[^\s\x02]*\Z", re.IGNORECASE)

    def handleMatch(
        self, m: re.Match[str], data: str
    ) -> tuple[etree.Element | None, int | None, int | None]:
        if self.URL_PREFIX.search(data, 0, m.start()):
            return None, None, None

        # -- Earlier processors replace hard breaks with placeholders. Only
        # -- breaks touching a delimiter count as surrounding whitespace.
        body = m.group(2)
        for placeholder in util.INLINE_PLACEHOLDER_RE.finditer(body):
            if placeholder.start() == 0 or placeholder.end() == len(body):
                node = self.md.treeprocessors["inline"].stashed_nodes.get(placeholder.group(1))
                if isinstance(node, etree.Element) and node.tag == "br":
                    return None, None, None

        element = etree.Element("s")
        element.text = body
        return element, m.start(), m.end()


class _StrikethroughExtension(Extension):
    """Reads `~~old~~` as struck-through text, as GitHub does.

    The tag is `<s>`, because `partition_html()` leaves out the text of a `<del>`. The text stays
    unless the caller asks for `skip_strikethrough`.
    """

    # -- A delimiter between punctuation and a word can open but not close;
    # -- between a word and punctuation it can close but not open. Consume
    # -- escaped characters together so an escaped tilde cannot close a span.
    RE = (
        r"(?<![~\\])(?:(?<![^\W_])|(?=~~[^\W_]))"
        r"(~~)(?![\s~])"
        r"((?:\\.|[^~\\]|~(?!~))+)"
        r"(?<!\s)~~(?!~)"
        r"(?:(?<=[^\W_]~~)|(?![^\W_]))"
    )

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        # -- before emphasis (60), so that either can be inside the other --
        md.inlinePatterns.register(_StrikethroughProcessor(self.RE, md), "strikethrough", 62)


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
            _KeepFootnotesExtension(),
            _ParenthesisListExtension(),
            *extensions,
            _ListOrTableAfterTextExtension(),
            _RawHtmlAutolinksExtension(),
            _StrikethroughExtension(),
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
