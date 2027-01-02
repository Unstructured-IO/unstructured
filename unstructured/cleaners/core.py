from __future__ import annotations

import quopri
import re
import sys
import unicodedata
from typing import Optional, Tuple

import numpy as np

from unstructured.file_utils.encoding import (
    format_encoding_str,
)
from unstructured.nlp.patterns import (
    BULLET_SPLIT_RE_0W,
    BULLETS_PATTERN,
    DOUBLE_PARAGRAPH_PATTERN_RE,
    E_BULLET_PATTERN,
    EMPHASIS_RE,
    LEADING_BULLET_RE,
    LINE_BREAK_RE,
    PARAGRAPH_PATTERN,
    PARAGRAPH_PATTERN_RE,
    UNAMBIGUOUS_BULLETS_PATTERN,
    UNAMBIGUOUS_BULLETS_RE,
    UNICODE_BULLETS_RE,
)


def clean_non_ascii_chars(text) -> str:
    """Cleans non-ascii characters from unicode string.

    Example
    -------
    \x88This text contains non-ascii characters!\x88
        -> This text contains non-ascii characters!
    """
    en = text.encode("ascii", "ignore")
    return en.decode()


def clean_bullets(text: str) -> str:
    """Cleans unicode bullets from a section of text.

    Example
    -------
    ●  This is an excellent point! -> This is an excellent point!
    """
    search = LEADING_BULLET_RE.match(text)
    if search is None:
        return text

    return text[search.end() :].strip()


def clean_ordered_bullets(text) -> str:
    """Cleans the start of bulleted text sections up to three “sub-section”
    bullets accounting numeric and alphanumeric types.

    Example
    -------
    1.1 This is a very important point -> This is a very important point
    a.b This is a very important point -> This is a very important point
    """
    text_sp = text.split()
    if not text_sp:
        return text
    text_cl = " ".join(text_sp[1:])
    if any(["." not in text_sp[0], ".." in text_sp[0]]):
        return text

    bullet = re.split(pattern=r"[\.]", string=text_sp[0])
    if not bullet[-1]:
        del bullet[-1]

    if len(bullet[0]) > 2:
        return text

    return text_cl


def clean_ligatures(text) -> str:
    """Replaces ligatures with their most likely equivalent characters.

    Example
    -------
    The beneﬁts -> The benefits
    High quality ﬁnancial -> High quality financial
    """
    ligatures_map = {
        "æ": "ae",
        "Æ": "AE",
        "ﬀ": "ff",
        "ﬁ": "fi",
        "ﬂ": "fl",
        "ﬃ": "ffi",
        "ﬄ": "ffl",
        "ﬅ": "st",  # U+FB05 LATIN SMALL LIGATURE LONG S T -> "st" (per Unicode NFKC)
        "ʪ": "ls",
        "œ": "oe",
        "Œ": "OE",
        "ȹ": "qp",
        "ﬆ": "st",
        "ʦ": "ts",
    }
    cleaned_text: str = text
    for k, v in ligatures_map.items():
        cleaned_text = cleaned_text.replace(k, v)

    return cleaned_text


def group_bullet_paragraph(paragraph: str) -> list[str]:
    """Join wrapped lines within each bullet and return a list of bullet items.

    For `Text.apply()` or a loader that expects a single string, use
    `group_broken_paragraphs` instead. It also handles bulleted text.

    >>> group_bullet_paragraph("• Red\\nfox\\n• Friendly\\nbear")
    ['• Red fox ', '• Friendly bear']
    """
    paragraph_pattern_re = re.compile(PARAGRAPH_PATTERN)

    # pytesseract converts some bullet points to standalone "e" characters.
    # Substitute "e" with bullets since they are later used in partition_text
    # to determine list element type.
    paragraph = E_BULLET_PATTERN.sub("·", paragraph).strip()

    bullet_paras = BULLET_SPLIT_RE_0W.split(paragraph)
    clean_paragraphs = []
    for bullet in bullet_paras:
        if bullet:
            clean_paragraphs.append(paragraph_pattern_re.sub(" ", bullet))
    return clean_paragraphs


def _group_emphasis_paragraph(paragraph: str) -> list[str]:
    """Join the wrapped lines of a paragraph that starts with emphasis, such as "*Note:* ...".

    A line that starts with emphasis or with a bullet starts a new paragraph, and so does the line
    after one that is emphasis as a whole, such as the heading "*Action items*".
    """
    groups: list[list[str]] = []
    asterisks = 0
    for line in paragraph.strip().split("\n"):
        text = line.strip()
        if (
            not groups
            # -- counting first keeps this linear: a group is joined at most once --
            or (
                asterisks == 2
                and groups[-1][-1].rstrip().endswith("*")
                and EMPHASIS_RE.fullmatch("\n".join(groups[-1]).strip())
            )
            or UNICODE_BULLETS_RE.match(text)
            or E_BULLET_PATTERN.match(text)
        ):
            groups.append([])
            asterisks = 0
        groups[-1].append(line)
        asterisks += line.count("*")

    paragraphs: list[str] = []
    for group in groups:
        text = "\n".join(group)
        if LEADING_BULLET_RE.match(text.strip()) or E_BULLET_PATTERN.match(text.strip()):
            paragraphs.extend(group_bullet_paragraph(text))
        else:
            paragraphs.append(re.sub(PARAGRAPH_PATTERN, " ", text))
    return paragraphs


# -- the glyphs that start the items of a list after its lead-in line; "-", "*" and "·" are not
#    among them because a line can also start with them as a sign, emphasis or an operator --
_LEAD_IN_LIST_BULLETS = ("\u2022", "\u25cf", "\u25cb")


def _split_off_bullet_lists(paragraph: str) -> list[str]:
    """Split a paragraph into its bulleted lists and the lines around them.

    A list can follow its lead-in line without a blank line, such as "Shopping list:" followed
    by "• milk" and "• bread" on the next lines. As one paragraph, its bullets were split off
    from their items when the lines were short, and its items were joined into the lead-in line
    when they were long. Each part is now grouped as if a blank line separated it from the next.

    Only lists whose items start with "•", "●" or "○" are split off. A list starts at such a
    line after a line that ends with ":", and after an item only another item or the lead-in of
    the next list may follow. Any other shape keeps the paragraph whole: a paragraph that starts
    with a bullet, a line that starts with "e " (an OCR bullet) or with another bullet glyph, a
    bullet glyph inside a line ("10 N·m", "*really*", "3 · 4", "• milk • eggs"), a bullet
    line without a lead-in, or a line after an item, which can continue that item.
    """
    stripped = paragraph.strip()
    if UNICODE_BULLETS_RE.match(stripped) or E_BULLET_PATTERN.search(stripped):
        return [paragraph]

    lines = paragraph.split("\n")
    for line in lines:
        text = line.strip()
        is_item = text.startswith(_LEAD_IN_LIST_BULLETS)
        body = text[1:] if is_item else text
        # -- the bullet splitters downstream also cut at a glyph inside a line, such as the "·"
        #    in "10 N·m" or the "*" of "*really*", so such a paragraph is grouped as before --
        if UNAMBIGUOUS_BULLETS_RE.search(body):
            return [paragraph]
        # -- a line is an item exactly when the bullet matcher downstream reads one there, which
        #    it does not for another glyph right after the bullet, as in "•- 5 °C" --
        if is_item != bool(UNICODE_BULLETS_RE.match(text)):
            return [paragraph]

    parts: list[str] = []
    start = 0
    in_list = False
    for idx, line in enumerate(lines):
        text = line.strip()
        if text.startswith(_LEAD_IN_LIST_BULLETS):
            if not (in_list or lines[idx - 1].strip().endswith(":")):
                return [paragraph]
            if not in_list:
                parts.append("\n".join(lines[start:idx]))
                start, in_list = idx, True
            continue
        if not in_list or not text:
            continue
        if not (
            text.endswith(":")
            and idx + 1 < len(lines)
            and lines[idx + 1].strip().startswith(_LEAD_IN_LIST_BULLETS)
        ):
            return [paragraph]
        parts.append("\n".join(lines[start:idx]))
        start, in_list = idx, False
    parts.append("\n".join(lines[start:]))
    return parts


# -- the bullet glyphs that are also ordinary symbols inside a line: "w * h", "10 N·m", "3 ∙ 4" --
_SYMBOL_BULLETS = ("*", "\u00b7", "\u2219")
# -- where a line or an inline item starts: after a line boundary (as in `str.splitlines()`), and
#    after a bullet glyph that isn't one of the symbols above --
_LINE_OR_ITEM_START_RE = re.compile(
    r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]"
    rf"|(?![{''.join(_SYMBOL_BULLETS)}])(?:{UNAMBIGUOUS_BULLETS_PATTERN})"
)
_NON_BULLET_CHAR_RE = re.compile(rf"(?!{BULLETS_PATTERN})\S")


def _rejoin_lines_cut_at_a_symbol(pieces: list[str]) -> list[str]:
    """Undo the cuts that `PARAGRAPH_PATTERN_RE` made at a "*", "·" or "∙" inside a line.

    `pieces` is the result of `PARAGRAPH_PATTERN_RE.split()`: text at the even positions and the
    delimiter between two texts at the odd ones. A symbol is inside a line when text other than
    bullet glyphs stands before it in the same line or inline item. Every other cut stays: at a line
    break, at another bullet glyph, and at a symbol that starts a line or an item, also in a run of
    them such as "* * *". A "*" that opens emphasis, such as "*Note:* ...", goes back to its text.
    """
    # -- fragments are joined once at the end, so a line with many symbols takes linear time --
    rejoined: list[list[str]] = []
    follows_text = False
    for idx, (delimiter, text) in enumerate(zip(["", *pieces[1::2]], pieces[::2])):
        # -- emphasis ends at the next "*", so the pieces up to the one after that are enough --
        if (
            delimiter == "*"
            and not follows_text
            and EMPHASIS_RE.match("".join(pieces[2 * idx - 1 : 2 * idx + 3]))
        ):
            delimiter, text = "", delimiter + text
        *earlier, last = _LINE_OR_ITEM_START_RE.split(text)
        if not (follows_text and delimiter in _SYMBOL_BULLETS):
            rejoined += [[delimiter], [text]]
            follows_text = False
        elif earlier and not earlier[0].strip():
            # -- the symbol ends its line, so only the symbol is put back --
            rejoined[-1].append(delimiter)
            rejoined.append([text])
        else:
            rejoined[-1] += [delimiter, text]
        follows_text = (follows_text and not earlier) or bool(_NON_BULLET_CHAR_RE.search(last))
    return ["".join(fragments) for fragments in rejoined]


# -- a line that starts with a list number, such as "1. " or "12) "; no more than nine digits, as in
#    CommonMark --
_LIST_NUMBER_RE = re.compile(r"([^\S\n]*)(\d{1,9})([.)])[^\S\n]+(?=\S)")


def _split_numbered_list(first_indent: str, paragraph: str) -> list[str]:
    """Split a paragraph that is a numbered list into its items, each with its wrapped lines.

    "1. Buy fresh milk at the market" and "2. Bake bread" on the next line are two items. A sentence
    can also wrap right before a number, so the paragraph is kept whole unless all of its numbers
    read as one list: the first line starts with 1, every other line that starts with a list number
    has the next one, with the same mark ("." or ")") and aligned on the left or on the right with
    the first, and no item has a lowercase first letter when that of the first one is uppercase.
    Quotes, brackets, digits and other signs before the first letter don't count.

    A line without a list number belongs to the item before it. Prose right after the list, with no
    blank line between them, looks the same as a wrapped line, so it stays part of the last item.

    `first_indent` is the indent of the first line when `paragraph` comes without it.
    """
    lines = [line for line in (first_indent + paragraph).split("\n") if line.strip()]
    items: list[list[str]] = []
    first_mark, first_start, first_end, first_is_upper = "", 0, 0, False
    for line in lines:
        match = _LIST_NUMBER_RE.match(line)
        if match is None:
            if not items:
                return [paragraph]
            items[-1].append(line)
            continue
        indent, number, mark = match.groups()
        start = len(indent)
        end = start + len(number)
        first_letter = next((c for c in line[match.end() :] if c.isalpha()), "")
        if not items:
            first_mark, first_start, first_end = mark, start, end
            first_is_upper = first_letter.isupper()
        if (
            int(number) != len(items) + 1
            or mark != first_mark
            or (start != first_start and end != first_end)
            or (first_is_upper and first_letter.islower())
        ):
            return [paragraph]
        items.append([line])
    return ["\n".join(item).strip() for item in items] if len(items) > 1 else [paragraph]


def group_broken_paragraphs(
    text: str,
    line_split: re.Pattern[str] = PARAGRAPH_PATTERN_RE,
    paragraph_split: re.Pattern[str] = DOUBLE_PARAGRAPH_PATTERN_RE,
) -> str:
    """Groups paragraphs that have line breaks for visual/formatting purposes.
    For example:

    '''The big red fox
    is walking down the lane.

    At the end of the lane
    the fox met a bear.'''

    Gets converted to

    '''The big red fox is walking down the lane.
    At the end of the land the fox met a bear.'''
    """
    paragraph_pattern_re = (
        PARAGRAPH_PATTERN
        if isinstance(PARAGRAPH_PATTERN, re.Pattern)
        else re.compile(PARAGRAPH_PATTERN)
    )

    # -- a caller that passes its own `line_split` keeps its paragraphs whole --
    paragraphs = [
        part
        for paragraph in paragraph_split.split(text)
        for part in (
            _split_off_bullet_lists(paragraph)
            if line_split is PARAGRAPH_PATTERN_RE
            else [paragraph]
        )
    ]
    clean_paragraphs = []
    separator = ""
    for paragraph in paragraphs:
        stripped_par = paragraph.strip()
        if not stripped_par:
            separator = paragraph
            continue
        # -- the separator before a paragraph includes the indent of its first line --
        first_indent = separator.rpartition("\n")[2]

        if EMPHASIS_RE.match(stripped_par):
            clean_paragraphs.extend(_group_emphasis_paragraph(paragraph))
            continue
        if UNICODE_BULLETS_RE.match(stripped_par) or E_BULLET_PATTERN.match(stripped_par):
            clean_paragraphs.extend(group_bullet_paragraph(paragraph))
            continue
        # NOTE(robinson) - This block is to account for lines like the following that shouldn't be
        # grouped together, but aren't separated by a double line break.
        #     Apache License
        #     Version 2.0, January 2004
        #     http://www.apache.org/licenses/
        para_split = line_split.split(paragraph)
        all_lines_short = all(len(line.strip().split(" ")) < 5 for line in para_split)
        if all_lines_short:
            if line_split is PARAGRAPH_PATTERN_RE:
                para_split = _rejoin_lines_cut_at_a_symbol(para_split)
            clean_paragraphs.extend(line for line in para_split if line.strip())
        else:
            items = [paragraph]
            if line_split is PARAGRAPH_PATTERN_RE:
                items = _split_numbered_list(first_indent, paragraph)
            clean_paragraphs.extend(paragraph_pattern_re.sub(" ", item) for item in items)

    return "\n\n".join(clean_paragraphs)


def new_line_grouper(
    text: str,
    paragraph_split: re.Pattern[str] = LINE_BREAK_RE,
) -> str:
    """
    Concatenates text document that has one-line paragraph break pattern

    For example,

    Iwan Roberts
    Roberts celebrating after scoring a goal for Norwich City
    in 2004

    Will be returned as:

    Iwan Roberts\n\nRoberts celebrating after scoring a goal for Norwich City\n\nin 2004
    """
    paragraphs = paragraph_split.split(text)
    clean_paragraphs = []
    for paragraph in paragraphs:
        if not paragraph.strip():
            continue
        clean_paragraphs.append(paragraph)
    return "\n\n".join(clean_paragraphs)


def blank_line_grouper(
    text: str,
    paragraph_split: re.Pattern = DOUBLE_PARAGRAPH_PATTERN_RE,
) -> str:
    """
    Concatenates text document that has blank-line paragraph break pattern

    For example,

    Vestibulum auctor dapibus neque.

    Nunc dignissim risus id metus.

    Will be returned as:

    Vestibulum auctor dapibus neque.\n\nNunc dignissim risus id metus.\n\n

    """
    return group_broken_paragraphs(text, paragraph_split=paragraph_split)


def auto_paragraph_grouper(
    text: str,
    line_split: re.Pattern[str] = LINE_BREAK_RE,
    max_line_count: int = 2000,
    threshold: float = 0.1,
) -> str:
    """
    Checks the ratio of new line (\n) over the total max_line_count

    If the ratio of new line is less than the threshold,
    the document is considered a new-line grouping type
    and return the original text

    If the ratio of new line is greater than or equal to the threshold,
    the document is considered a blank-line grouping type
    and passed on to blank_line_grouper function
    """
    limit = min(max_line_count, sys.maxsize)
    lines = line_split.split(text, maxsplit=max(0, limit))[:limit]
    line_count, empty_line_count = 0, 0
    for line in lines:
        line_count += 1
        if not line.strip():
            empty_line_count += 1
    ratio = empty_line_count / line_count

    # NOTE(klaijan) - for ratio < threshold, we pass to new-line grouper,
    # otherwise to blank-line grouper
    if ratio < threshold:
        return new_line_grouper(text)
    else:
        return blank_line_grouper(text)


# TODO(robinson) - There's likely a cleaner was to accomplish this and get all of the
# unicode characters instead of just the quotes. Doing this for now since quotes are
# an issue that are popping up in the SEC filings tests
def replace_unicode_quotes(text: str) -> str:
    """Replaces unicode bullets in text with the expected character

    Example
    -------
    \x93What a lovely quote!\x94 -> “What a lovely quote!”
    """
    # NOTE(robinson) - We should probably make this something more sane like a regex
    # instead of a whole big series of replaces
    text = text.replace("\x91", "‘")
    text = text.replace("\x92", "’")
    text = text.replace("\x93", "“")
    text = text.replace("\x94", "”")
    text = text.replace("&apos;", "'")
    text = text.replace("â\x80\x99", "'")
    text = text.replace("â\x80“", "–")
    text = text.replace("â\x80”", "—")
    text = text.replace("â\x80˜", "‘")
    text = text.replace("â\x80¦", "…")
    text = text.replace("â\x80™", "’")
    text = text.replace("â\x80œ", "“")
    text = text.replace("â\x80?", "”")
    text = text.replace("â\x80ť", "”")
    text = text.replace("â\x80ś", "“")
    text = text.replace("â\x80¨", "—")
    text = text.replace("â\x80ł", "″")
    # -- quotation marks decoded as Latin-1; the rows below would leave their third byte behind --
    text = text.replace("â\x80\x98", "‘")
    text = text.replace("â\x80\x9a", "‚")
    text = text.replace("â\x80\x9b", "‛")
    text = text.replace("â\x80\x9c", "“")
    text = text.replace("â\x80\x9d", "”")
    text = text.replace("â\x80\x9e", "„")
    text = text.replace("â\x80\x9f", "‟")
    # -- likewise for footnote marks, bullets and single angle quotation marks --
    text = text.replace("â\x80\xa0", "†")
    text = text.replace("â\x80\xa1", "‡")
    text = text.replace("â\x80\xa2", "•")
    text = text.replace("â\x80\xb9", "‹")
    text = text.replace("â\x80\xba", "›")
    text = text.replace("â\x80Ž", "")
    text = text.replace("â\x80‚", "")
    text = text.replace("â\x80‰", "")
    text = text.replace("â\x80‹", "")
    text = text.replace("â\x80", "")
    text = text.replace("â\x80s'", "")
    return text


tbl = dict.fromkeys(
    i for i in range(sys.maxunicode) if unicodedata.category(chr(i)).startswith("P")
)


def remove_punctuation(s: str) -> str:
    """Removes punctuation from a given string."""
    return s.translate(tbl)


def remove_sentence_punctuation(s: str, exclude_punctuation: Optional[list]) -> str:
    tbl_new = tbl.copy()
    if exclude_punctuation:
        for punct in exclude_punctuation:
            tbl_new.pop(ord(punct), None)
    s = s.translate(tbl_new)
    return s


# Whitespace that separates words but is not a plain space: NBSP, line breaks, tabs,
# vertical tabs and form feeds. Both cleaners use this set so link offsets stay aligned
# with the cleaned text.
_EXTRA_WHITESPACE = "\xa0\r\n\t\v\f"
_EXTRA_WHITESPACE_CHARS = frozenset(_EXTRA_WHITESPACE)
_EXTRA_WHITESPACE_RE = re.compile(f"[{_EXTRA_WHITESPACE}]")


def clean_extra_whitespace(text: str) -> str:
    """Cleans extra whitespace characters that appear between words.

    Example
    -------
    ITEM 1.     BUSINESS -> ITEM 1. BUSINESS
    ITEM\\t1.\\tBUSINESS -> ITEM 1. BUSINESS
    """
    cleaned_text = _EXTRA_WHITESPACE_RE.sub(" ", text)
    cleaned_text = re.sub(r"([ ]{2,})", " ", cleaned_text)
    return cleaned_text.strip()


def clean_dashes(text: str) -> str:
    """Cleans dash characters in text.

    Example
    -------
    ITEM 1. -BUSINESS -> ITEM 1.  BUSINESS
    """
    # NOTE(Yuming): '\u2013' is the unicode string of 'EN DASH', a variation of "-"
    return re.sub(r"[-\u2013]", " ", text).strip()


def clean_trailing_punctuation(text: str) -> str:
    """Clean all trailing punctuation in text

    Example
    -------
    ITEM 1.     BUSINESS. -> ITEM 1.     BUSINESS
    """
    return text.strip().rstrip(".,:;")


def replace_mime_encodings(text: str, encoding: str = "utf-8") -> str:
    """Replaces MIME encodings with their equivalent characters in the specified encoding.

    Example
    -------
    5 w=E2=80-99s -> 5 w’s
    """
    formatted_encoding = format_encoding_str(encoding)
    return quopri.decodestring(text.encode(formatted_encoding)).decode(formatted_encoding)


# Leading global inline flags such as `(?i)` must stay at the start of the expression, so they are
# kept outside the group that anchors the rest of the pattern. Python also accepts `(?#...)`
# comments before and between them, and whitespace and `#` comments once `(?x)` is on. `t` is
# the TEMPLATE flag: Python 3.11 and 3.12 accept it, and 3.13 rejects it when the pattern compiles.
_GLOBAL_FLAGS = re.compile(r"\(\?[aiLmstux]+\)")
_VERBOSE_SPACE = frozenset(" \t\n\r\v\f")


def _skip_past(pattern: str, pos: int, stop: str) -> int:
    # Like Python's regex tokenizer, a backslash and the character after it are one token, so
    # `\)` does not close a comment group and a backslash-newline does not end a verbose comment.
    while pos < len(pattern):
        if pattern[pos] == "\\":
            pos += 2
        elif pattern[pos] == stop:
            return pos + 1
        else:
            pos += 1
    return len(pattern)


def _split_leading_flags(pattern: str) -> Tuple[str, str]:
    pos = end = 0
    verbose = False
    while pos < len(pattern):
        if verbose and pattern[pos] in _VERBOSE_SPACE:
            pos += 1
        elif verbose and pattern[pos] == "#":
            pos = _skip_past(pattern, pos + 1, "\n")
        elif pattern.startswith("(?#", pos):
            pos = _skip_past(pattern, pos + 3, ")")
        elif flag := _GLOBAL_FLAGS.match(pattern, pos):
            verbose = verbose or "x" in flag.group()
            pos = end = flag.end()
        else:
            break
    flags, body = pattern[:end], pattern[end:]
    # In verbose mode a trailing `# comment` would swallow the closing parenthesis of the group.
    return flags, f"{body}\n" if verbose else body


def clean_prefix(text: str, pattern: str, ignore_case: bool = False, strip: bool = True) -> str:
    """Removes prefixes from a string according to the specified pattern. Strips leading
    whitespace if the strip parameter is set to True.

    Input
    -----
    text: The text to clean
    pattern: The pattern for the prefix. Can be a simple string or a regex pattern
    ignore_case: If True, ignores case in the pattern
    strip: If True, removes leading whitespace from the cleaned string.
    """
    flags = re.IGNORECASE if ignore_case else 0
    # Compile the pattern as given first, so a malformed one raises instead of closing the group.
    re.compile(pattern, flags)
    leading_flags, body = _split_leading_flags(pattern)
    clean_text = re.sub(rf"{leading_flags}^(?:{body})", "", text, flags=flags)
    clean_text = clean_text.lstrip() if strip else clean_text
    return clean_text


def clean_postfix(text: str, pattern: str, ignore_case: bool = False, strip: bool = True) -> str:
    """Removes postfixes from a string according to the specified pattern. Strips trailing
    whitespace if the strip parameters is set to True.

    Input
    -----
    text: The text to clean
    pattern: The pattern for the postfix. Can be a simple string or a regex pattern
    ignore_case: If True, ignores case in the pattern
    strip: If True, removes trailing whitespace from the cleaned string.
    """
    flags = re.IGNORECASE if ignore_case else 0
    # Compile the pattern as given first, so a malformed one raises instead of closing the group.
    re.compile(pattern, flags)
    leading_flags, body = _split_leading_flags(pattern)
    clean_text = re.sub(rf"{leading_flags}(?:{body})$", "", text, flags=flags)
    clean_text = clean_text.rstrip() if strip else clean_text
    return clean_text


def clean(
    text: str,
    extra_whitespace: bool = False,
    dashes: bool = False,
    bullets: bool = False,
    trailing_punctuation: bool = False,
    lowercase: bool = False,
) -> str:
    """Cleans text.

    Input
    -----
    extra_whitespace: Whether to clean extra whitespace characters in text.
    dashes: Whether to clean dash characters in text.
    bullets: Whether to clean unicode bullets from a section of text.
    trailing_punctuation: Whether to clean all trailing punctuation in text.
    lowercase: Whether to return lowercase text.
    """

    cleaned_text = text.lower() if lowercase else text
    cleaned_text = (
        clean_trailing_punctuation(cleaned_text) if trailing_punctuation else cleaned_text
    )
    cleaned_text = clean_dashes(cleaned_text) if dashes else cleaned_text
    cleaned_text = clean_extra_whitespace(cleaned_text) if extra_whitespace else cleaned_text
    cleaned_text = clean_bullets(cleaned_text) if bullets else cleaned_text
    return cleaned_text.strip()


def bytes_string_to_string(text: str, encoding: str = "utf-8"):
    """Converts a string representation of a byte string to a regular string using the
    specified encoding."""
    text_bytes = bytes([ord(char) for char in text])
    formatted_encoding = format_encoding_str(encoding)
    return text_bytes.decode(formatted_encoding)


def clean_extra_whitespace_with_index_run(text: str) -> Tuple[str, np.ndarray]:
    """Cleans extra whitespace characters that appear between words.
    Calculate distance between characters of original text and cleaned text.

    Returns cleaned text along with array of indices it has moved from original.

    Example
    -------
    ITEM 1.     BUSINESS -> ITEM 1. BUSINESS
    array([0., 0., 0., 0., 0., 0., 0., 0., 1., 2., 3., 4., 4., 4., 4., 4., 4.,
           4., 4., 4.]))
    """

    # Replace non-breaking space, line breaks, tabs, vertical tabs and form feeds
    # with a space (using translation table for speed). Same set as clean_extra_whitespace().
    translate_table = {ord(char): ord(" ") for char in _EXTRA_WHITESPACE_CHARS}
    cleaned_text = text.translate(translate_table)
    # Collapse multiple spaces into one (keeps only single runs)
    cleaned_text = re.sub(r"([ ]{2,})", " ", cleaned_text)

    cleaned_text = cleaned_text.strip()

    moved_indices = np.zeros(len(text))

    cleaned_len = len(cleaned_text)

    ws_chars = _EXTRA_WHITESPACE_CHARS  # For a quick lookup

    distance = 0
    original_index = 0
    cleaned_index = 0

    while cleaned_index < cleaned_len:
        c_orig = text[original_index]
        c_clean = cleaned_text[cleaned_index]

        if c_orig == c_clean or (c_orig in ws_chars and c_clean == " "):
            moved_indices[original_index] = distance
            original_index += 1
            cleaned_index += 1
            continue

        distance += 1
        moved_indices[original_index] = distance
        original_index += 1

    moved_indices[original_index:] = distance

    return cleaned_text, moved_indices


def index_adjustment_after_clean_extra_whitespace(index, moved_indices) -> int:
    return int(index - moved_indices[index])
