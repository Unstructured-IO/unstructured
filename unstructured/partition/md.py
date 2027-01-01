from __future__ import annotations

import bisect
import itertools
import re
import xml.etree.ElementTree as etree
from html import escape
from typing import IO, Any, Optional

import markdown
from markdown.blockparser import BlockParser
from markdown.blockprocessors import BlockProcessor, ReferenceProcessor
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


def _is_accepted(line: str, fence: str) -> bool:
    """True when the `fenced_code` extension reads `line` as the opening fence of a block."""
    match = FencedBlockPreprocessor.FENCED_BLOCK_RE.match(f"{line}\n{fence}")
    if match is None:
        return False
    # -- it skips a block with text after the braces, e.g. "```{.js} {1,3}" --
    attrs = match["attrs"]
    return not attrs or not get_attrs_and_remainder(attrs)[1]


class _CodeLineFinder(Preprocessor):
    """Collects the lines of code and raw HTML in the document.

    The `fenced_code` extension leaves a fence in place when it is indented or in a blockquote.
    Python-Markdown then divides it into blocks at each blank line, and nothing in a block shows
    that it is from a code fence, so this looks for the fences in the whole document first. As in
    CommonMark, a fence ends at a bare fence of the same character that is at least as long, or
    where the blockquote or list item it is in ends.

    The document is not changed, so Python-Markdown reads the code as it does without this.
    """

    QUOTE_RE = re.compile(r"[ ]{0,3}>[ ]?")
    # -- a line like "* * *", which is not a list in a list --
    BREAK_RE = re.compile(r"[ ]{0,3}([*-])(?:[ ]*\1){2,}[ ]*$")
    # -- a list marker with the space after it, or the indentation of a code block --
    INDENT_RE = re.compile(r"[ ]{0,3}(?:[*+-]|\d{1,9}[.)])(?:[ ]{1,4}(?=[^ ])|[ ]|$)|[ ]{4}")
    # -- the start of a footnote or a definition, whose other lines are indented by four columns --
    NOTE_RE = re.compile(r"[ ]{0,3}(?:\[\^[^\]]*\]:|:(?=[ ]))[ ]*")

    FENCE_RE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})")
    # -- a quoted attribute value, like `title="a"` --
    QUOTED_RE = re.compile(r"""=(?:"[^"]*"|'[^']*')""")
    HTML_RE = re.compile(
        r"[ ]{0,3}<(!--|!\[CDATA\[|\?|![a-zA-Z]|/?[a-zA-Z][a-zA-Z0-9]*(?![^\s/>]))"
    )
    # -- what ends the raw HTML that is not in a tag; the last one is a declaration --
    HTML_ENDS = {"!--": "-->", "![CDATA[": "]]>", "?": "?>", "!": ">"}
    BLANK_RE = re.compile(r"[ ]*$")

    def __init__(self, md: markdown.Markdown, code_lines: set[str]):
        super().__init__(md)
        self.code_lines = code_lines
        # -- the first and last line of each fenced code block that starts at the margin --
        self.fenced_blocks: list[tuple[int, int]] = []
        # -- the first line of the code or raw HTML that goes on to the end of the document --
        self.unclosed_block = -1
        # -- the same for other code and raw HTML, and what ends it --
        self.other_blocks: list[tuple[int, int, str]] = []
        # -- the last line with each of `HTML_ENDS` --
        self.last_html_ends: dict[str, int] = {}

    def run(self, lines: list[str]) -> list[str]:
        self.code_lines.clear()
        self.fenced_blocks.clear()
        self.unclosed_block = -1
        self.other_blocks.clear()
        self.last_html_ends = {
            end: idx
            for idx, line in enumerate(lines)
            for end in self.HTML_ENDS.values()
            if end in line
        }
        block_idx = 0
        is_fence = False
        # -- what the line is in, outermost first: 0 for a blockquote, otherwise the number of
        # -- columns a list item is indented by --
        containers: list[int] = []
        # -- matches the last line of the code or raw HTML that the line is in --
        end_re: re.Pattern[str] | None = None
        is_after_blank = False

        for idx, line in enumerate(lines):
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
                end_re = self._find_end(line, start, idx)
                if end_re is not None:
                    self.code_lines.add(_bare_line(line))
                    block_idx = idx
                    is_fence = self.opening_fence(line, start) is not None
                continue
            self.code_lines.add(_bare_line(line))
            if end_re.match(line, start):
                if lines[block_idx].startswith(("`", "~")):
                    self.fenced_blocks.append((block_idx, idx))
                else:
                    end = "blank" if end_re is self.BLANK_RE else "fence" if is_fence else "html"
                    self.other_blocks.append((block_idx, idx, end))
                end_re = None

        if end_re is not None:
            self.unclosed_block = block_idx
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

    def opening_fence(self, line: str, start: int = 0) -> str | None:
        """The fence of the code block that starts on this line, if one does."""
        match = self.FENCE_RE.match(line, start)
        if match is None:
            return None
        fence = match[1]
        # -- A line with more backticks is text if as many of them close the inline code that it
        # -- starts with. `fenced_code` accepts others in the attributes, like "```{.py title=`a`}".
        rest = line[match.end() :]
        if "`" in fence and "`" in rest:
            runs = re.findall("`+", self.QUOTED_RE.sub(" ", rest))
            is_text = len(fence) in map(len, runs)
            return None if is_text or not _is_accepted(line[match.start(1) :], fence) else fence
        return fence

    def _find_end(self, line: str, start: int, idx: int) -> re.Pattern[str] | None:
        """What ends the code or raw HTML that starts on this line and goes on after it."""
        if fence := self.opening_fence(line, start):
            return re.compile(rf"[ ]{{0,3}}{fence}{fence[0]}*[ ]*$")

        match = self.HTML_RE.match(line, start)
        start_text = match.group(1) if match else ""
        tag = start_text.lstrip("/").lower()
        if start_text.startswith(("!", "?")):
            end = self.HTML_ENDS.get(start_text, self.HTML_ENDS["!"])
            if start_text != "!--" and self.last_html_ends.get(end, -1) < idx:
                # -- it never ends, so only some versions of Python read the rest as raw HTML --
                return None
            end_re = re.compile(f".*{re.escape(end)}")
        elif tag in ("pre", "script", "style", "textarea"):
            # -- an end tag can have more in it, like "</script >" --
            end_re = re.compile(rf".*</{tag}(?:[\s/>]|$)", re.IGNORECASE)
        elif self.md.is_block_level(tag):
            end_re = self.BLANK_RE
        else:
            return None
        return None if end_re.match(line, start) else end_re


class _ClosingFences:
    """The lines that can close a code block, as in CommonMark."""

    CLOSING_RE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})[ ]*")

    def __init__(self, lines: list[str]):
        self.n_lines = len(lines)
        self.line_nums: dict[str, list[int]] = {"`": [], "~": []}
        self.lengths: dict[str, list[int]] = {"`": [], "~": []}
        # -- for each of them, the position in these lists of the next one that is longer --
        self.next_longer: dict[str, list[int]] = {"`": [], "~": []}
        shorter: dict[str, list[int]] = {"`": [], "~": []}
        for idx, line in enumerate(lines):
            match = self.CLOSING_RE.fullmatch(line)
            if match is None:
                continue
            char, length = match[1][0], len(match[1])
            pos = len(self.lengths[char])
            while shorter[char] and self.lengths[char][shorter[char][-1]] < length:
                self.next_longer[char][shorter[char].pop()] = pos
            shorter[char].append(pos)
            self.line_nums[char].append(idx)
            self.lengths[char].append(length)
            self.next_longer[char].append(self.n_lines)

    def first_after(self, idx: int, fence: str) -> int:
        """The first line after `idx` that closes `fence`, or the number of lines without one."""
        line_nums, lengths = self.line_nums[fence[0]], self.lengths[fence[0]]
        pos = bisect.bisect_right(line_nums, idx)
        # -- each step is to a longer fence, so there are fewer steps than characters in `fence` --
        while pos < len(lengths) and lengths[pos] < len(fence):
            pos = self.next_longer[fence[0]][pos]
        return line_nums[pos] if pos < len(lengths) else self.n_lines


class _FencePreprocessor(Preprocessor):
    """Stores a code block that `fenced_code` would not recognize, as `fenced_code` stores others.

    Any text can follow the language on an opening fence, e.g. "```python title="app.py"", and the
    closing fence can be indented or longer. The `fenced_code` extension only accepts its own
    options and an identical closing fence. It would not recognize the block and could read one of
    its fences as the start of another block, turning the text up to the next fence into code.

    Each of these blocks is given to `fenced_code` alone, with fences it accepts. A placeholder
    takes the place of the block, so its fences can't pair with any other line.

    A line at the margin can also look like an opening fence when it ends an indented block or is in
    raw HTML. Such a line is indented by a space, so that it can't pair with a fence after it.

    `_CodeLineFinder` and `fenced_code` can disagree on where a block ends. Every block after that
    may then start at the wrong line, so the rest of the document is left as it is. The rest starts
    where neither this class nor `fenced_code` alone is in a block, so `fenced_code` reads it as it
    would without this class.

    This runs as the first step of `fenced_code`, so a preprocessor from a caller's `extensions`
    that runs before `fenced_code` reads these blocks as it reads any other.
    """

    OPENING_RE = re.compile(r"(?P<fence>`{3,}|~{3,})(?P<short>[ ]*\.?[\w#.+-]*).*")

    def __init__(
        self,
        md: markdown.Markdown,
        code_line_finder: _CodeLineFinder,
        fenced_code: FencedBlockPreprocessor,
    ):
        super().__init__(md)
        self.code_line_finder = code_line_finder
        self.run_fenced_code = fenced_code.run

    def run(self, lines: list[str]) -> list[str]:
        return self.run_fenced_code(self._store_blocks(self.code_line_finder.run(lines)))

    def _store_blocks(self, lines: list[str]) -> list[str]:
        lines = lines.copy()
        strays, n_reliable = self._stray_fences(lines)
        for idx in strays:
            lines[idx] = f" {lines[idx]}"

        out: list[str] = []
        next_idx = 0
        for start, end in self.code_line_finder.fenced_blocks:
            if start >= n_reliable:
                break
            match = self.OPENING_RE.fullmatch(lines[start])
            assert match is not None
            fence = match["fence"]
            is_accepted = _is_accepted(lines[start], fence)
            if is_accepted and lines[end].rstrip(" ") == fence:
                continue
            info = lines[start][len(fence) :] if is_accepted else match["short"]
            code = lines[start + 1 : end]
            # -- The shortest fence that is not in the code. The length only depends on this block,
            # -- so many short blocks can't each get a long fence.
            used = {len(f) for line in code for f in re.findall("`{3,}|~{3,}", line)}
            fence = fence[0] * next(n for n in itertools.count(3) if n not in used)
            out += lines[next_idx:start]
            out += self.run_fenced_code([fence + info, *code, fence])
            next_idx = end + 1
        return out + lines[next_idx:]

    def _stray_fences(self, lines: list[str]) -> tuple[list[int], int]:
        """The lines that `fenced_code` would pair with a fence outside of the block they are in.

        Also returns how many lines there are before the first one where it is unclear which fences
        belong together.
        """
        finder = self.code_line_finder
        other_blocks = finder.other_blocks.copy()
        if finder.unclosed_block >= 0 and not finder.opening_fence(lines[finder.unclosed_block]):
            other_blocks.append((finder.unclosed_block, len(lines) - 1, "nothing"))
        # -- the blocks with a clear end --
        clear = [(start, end) for start, end, by in finder.other_blocks if by != "blank"]
        clear = sorted(finder.fenced_blocks + clear)
        closing_fences = _ClosingFences(lines)
        same_lines: dict[str, list[int]] = {}
        for idx, line in enumerate(lines):
            if line.startswith(("```", "~~~")):
                same_lines.setdefault(line.rstrip(" "), []).append(idx)
        strays: list[int] = []
        # -- the blocks in raw HTML that `fenced_code` reads, as it does without this --
        kept: list[tuple[int, int]] = []

        for start, end, ended_by in other_blocks:
            idx = start + 1
            while idx <= end:
                fence = finder.opening_fence(lines[idx])
                if fence is None:
                    idx += 1
                    continue
                closing = closing_fences.first_after(idx, fence)
                is_unclear = ended_by == "nothing"
                if closing > end and ended_by in ("blank", "html"):
                    # -- The code may go on after the raw HTML, e.g. after a blank line in a
                    # -- `<details>` or after an arrow in a diagram that is commented out. Then the
                    # -- finder takes its closing fence for an opening one or for raw HTML.
                    pos = bisect.bisect_left(clear, (closing, 0)) - 1
                    is_in_clear_block = pos >= 0 and closing <= clear[pos][1]
                    is_unclear = ended_by == "blank" or (
                        closing < len(lines) and not is_in_clear_block
                    )
                is_read = (
                    closing < len(lines)
                    and lines[closing].rstrip(" ") == fence
                    and _is_accepted(lines[idx], fence)
                )
                if is_unclear:
                    blocks = [block for block in finder.fenced_blocks if block[0] < idx] + kept
                    if is_read and ended_by != "nothing":
                        blocks.append((idx, closing))
                    n_reliable = min(idx, self._last_common_line(lines, same_lines, idx, blocks))
                    return [i for i in strays if i < n_reliable], n_reliable
                if is_read and closing <= end:
                    kept.append((idx, closing))
                else:
                    inside = range(idx, min(closing, end) + 1)
                    strays += [i for i in inside if self._read_end(lines, same_lines, i) >= 0]
                idx = closing + 1
        return strays, len(lines)

    def _last_common_line(
        self,
        lines: list[str],
        same_lines: dict[str, list[int]],
        idx: int,
        blocks: list[tuple[int, int]],
    ) -> int:
        """The last line up to `idx` from where the document can be left as it is.

        `blocks` are the ones before that line, and can include one that starts at `idx`. A line in
        one of them, or in a block that `fenced_code` would read without this class, does not
        qualify: `fenced_code` could then take a closing fence for an opening one.
        """
        # -- the line after the block at `idx`, if there is one --
        after = max([idx - 1, *(end for _, end in blocks)]) + 1
        # -- the blocks that `fenced_code` reads in the document as it is --
        blocks = blocks.copy()
        i = 0
        while i < after:
            end = self._read_end(lines, same_lines, i)
            if end >= 0:
                blocks.append((i, end))
                i = end
            i += 1

        first = last = -1
        for start, end in sorted(blocks):
            if start > last:
                first = start
            last = max(last, end)
        return first if after <= last else after

    def _read_end(self, lines: list[str], same_lines: dict[str, list[int]], idx: int) -> int:
        """Where the block ends that `fenced_code` can read from line `idx`, or -1 without one.

        `same_lines` has the line numbers of each text that starts with a fence.
        """
        match = self.OPENING_RE.fullmatch(lines[idx])
        if match is None or not _is_accepted(lines[idx], match["fence"]):
            return -1
        same = same_lines.get(match["fence"], [])
        pos = bisect.bisect_right(same, idx)
        return same[pos] if pos < len(same) else -1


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
        code_line_finder = _CodeLineFinder(md, code_lines)
        # -- another extension can register its own preprocessor, which may use the whole info
        # -- string --
        fenced_code = None
        if "fenced_code_block" in md.preprocessors:
            fenced_code = md.preprocessors["fenced_code_block"]
        if type(fenced_code) is FencedBlockPreprocessor:
            # -- Not registered on its own: whatever its priority, another preprocessor could run
            # -- between the two and miss the blocks that are already stored.
            fence_preprocessor = _FencePreprocessor(md, code_line_finder, fenced_code)
            setattr(fenced_code, "run", fence_preprocessor.run)
        else:
            # -- after line endings and tabs are normalized (30), before `fenced_code` (25) --
            md.preprocessors.register(code_line_finder, "code_line_finder", 26)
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
            *extensions,
            _ListOrTableAfterTextExtension(),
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
