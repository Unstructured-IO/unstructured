import re
from typing import Final, List

# NOTE(robinson) - Modified from answers found on this stackoverflow post
# ref: https://stackoverflow.com/questions/16699007/
# regular-expression-to-match-standard-10-digit-phone-number
US_PHONE_NUMBERS_PATTERN = (
    r"(?:\+?(\d{1,3}))?[-. (]*(\d{3})?[-. )]*(\d{3})[-. ]*(\d{4})(?: *x(\d+))?\s*$"
)
US_PHONE_NUMBERS_RE = re.compile(US_PHONE_NUMBERS_PATTERN)
# A number with its area code and separators, anywhere in a section of text. The pattern above
# only matches at the end of the text. The lookarounds skip country codes and parts of longer IDs.
# Area codes and exchanges start with 2-9.
US_PHONE_NUMBERS_IN_TEXT_RE = re.compile(
    r"(?<![\w+.-])(?<!\d[^\S\r\n])(?<!\d[^\S\r\n]{2})"
    r"(?<!\+\d\d\)[^\S\r\n])(?<!\+\d{3}\)[^\S\r\n])(?<!\(0\)[^\S\r\n])"
    r"(?<!\(0\))(?<!\+\d\d\))(?<!\+\d{3}\))"
    r"(?:\+?1[-. ]?)?(?:\([2-9]\d{2}\)[-. ]?|[2-9]\d{2}[-. ])[2-9]\d{2}[-. ]\d{4}(?: *x\d+)?"
    r"(?![\w-]|\.\d|[^\S\r\n]+\d{3})"
)

# NOTE(robinson) - Based on this regex from regex101. Regex was updated to run fast
# and avoid catastrophic backtracking
# ref: https://regex101.com/library/oR3jU1?page=673
US_CITY_STATE_ZIP_PATTERN = (
    r"(?i)\b(?:[A-Z][a-z.'’-]{1,15}[ ]?){1,5},\s?"
    r"(?:Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida"
    r"|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland"
    r"|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|"
    r"New[ ]Hampshire|New[ ]Jersey|New[ ]Mexico|New[ ]York|North[ ]Carolina|North[ ]Dakota"
    r"|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode[ ]Island|South[ ]Carolina|South[ ]Dakota"
    r"|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West[ ]Virginia|Wisconsin|Wyoming"
    r"|AL|AK|AS|AZ|AR|CA|CO|CT|DE|D\.?C\.?|FM|FL|GA|GU|HI|ID|IL|IN|IA|KS|KY|LA|ME|MH|MD|MA|MI|MN"
    r"|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|MP|OH|OK|OR|PW|PA|PR|RI|SC|SD|TN|TX|UT|VT|VI|VA|"
    r"WA|WV|WI|WY)(, |\s)?(?:\b\d{5}(?:-\d{4})?\b)"
)
US_CITY_STATE_ZIP_RE = re.compile(US_CITY_STATE_ZIP_PATTERN)

UNICODE_BULLETS: Final[List[str]] = [
    "\u0095",
    "\u2022",
    "\u2023",
    "\u2043",
    "\u3164",
    "\u204c",
    "\u204d",
    "\u2219",
    "\u25cb",
    "\u25cf",
    "\u25d8",
    "\u25e6",
    "\u2619",
    "\u2765",
    "\u2767",
    "\u29be",
    "\u29bf",
    "\u002d",
    "\u2013",
    "",
    r"\*",
    "\x95",
    "·",
]
BULLETS_PATTERN = "|".join(UNICODE_BULLETS)

# NOTE - `-` (U+002D) and `–` (U+2013) are bullet glyphs *and* ordinary punctuation: an
# intra-word hyphen, an intra-number separator, or a minus sign. Two conditions have to
# hold before one of them may be read as a bullet, or ordinary text loses characters:
#
#   1. It must be at the start of a line. Used as an UNANCHORED delimiter, every
#      hyphenated value is shredded ("090-1234-5678" -> three paragraphs).
#   2. It must be followed by whitespace (or end there). A bullet is separated from the
#      item it introduces; a sign is not. Without this, "-123.45" reads as a bullet and
#      is silently rewritten to "123.45", flipping the value. Compare E_BULLET_PATTERN
#      below, which already requires `(?=\s)` for the same reason.
#
# They stay in UNICODE_BULLETS so `clean_bullets`, `is_bulleted_text` and
# `_is_empty_bullet` still recognise a leading "- item", via the qualified alternation in
# UNICODE_BULLETS_RE.
AMBIGUOUS_BULLETS: Final[List[str]] = ["-", "\u2013"]
UNAMBIGUOUS_BULLETS_PATTERN = "|".join(b for b in UNICODE_BULLETS if b not in AMBIGUOUS_BULLETS)
AMBIGUOUS_BULLETS_PATTERN = "|".join(AMBIGUOUS_BULLETS)
# An ambiguous glyph is a bullet only when whitespace (or the end of the text) follows it.
QUALIFIED_AMBIGUOUS_BULLET = f"(?:{AMBIGUOUS_BULLETS_PATTERN})(?=\\s|$)"
# NOTE - The Japanese bullet "・" (U+30FB, half-width U+FF65) also separates words inside a
# line ("トム・ハンクス"), so condition 1 above applies to it. Condition 2 doesn't: Japanese has no
# space after the bullet ("・印鑑"). A separating "・" is rarely mistaken for a bullet, because
# Japanese line breaking rules don't allow it at the start of a line. Text wrapped without
# these rules can have one there. group_bullet_paragraph() keeps it in its item when it can be
# part of a name (WRAPPED_KATAKANA_RE); anywhere else it is read as a bullet.
#
# It is not in UNICODE_BULLETS, because the patterns built from that list also match inside a
# line. The patterns below add it at the start of a line only.
JAPANESE_BULLETS: Final[List[str]] = ["\u30fb", "\uff65"]
# A run of them ("・・・") is an ellipsis. Another glyph after one is text ("・○○株式会社").
JAPANESE_BULLET = f"[{''.join(JAPANESE_BULLETS)}](?![{''.join(JAPANESE_BULLETS)}])"
# Any whitespace except a newline or carriage return. Indentation may be a tab, a NO-BREAK
# SPACE or an EM SPACE in extracted text, so the class has to be wider than " \t".
#
# It deliberately still admits FORM FEED, VERTICAL TAB, NEL, LINE SEPARATOR and friends.
# Those sit BETWEEN the newline and the bullet, so a class that refused them would leave
# the `(?<=\n)` lookbehind unable to reach the dash, and "- a\n\x0c- b" would collapse into
# a single item instead of two. They are consumed rather than preserved, which matches the
# previous behaviour: the paragraph is rejoined with `PARAGRAPH_PATTERN` (`\s*\n\s*`)
# substituted for a space, so this whitespace was normalised away regardless.
NON_NEWLINE_WHITESPACE = r"[^\S\n\r]*"
# The ambiguous branch is anchored to the start of a line so this regex stays safe under
# `.split()` as well as `.match()`: unanchored, it splits "Amount - forty" mid-line.
# Indentation is deliberately NOT consumed here -- that would make `.match()` strip a
# leading "  - item" while leaving "  \u25cf item" alone, an asymmetry between glyph
# classes. BULLET_SPLIT_RE_0W below handles indentation for the splitting path.
UNICODE_BULLETS_RE = re.compile(
    f"(?:(?:{UNAMBIGUOUS_BULLETS_PATTERN})|(?:(?:(?<=\\n)|\\A){QUALIFIED_AMBIGUOUS_BULLET}))"
    f"(?!{BULLETS_PATTERN})"
    f"|(?:(?<=\\n)|\\A){JAPANESE_BULLET}",
)
# zero-width positive lookahead so bullet characters will not be removed when using
# .split(). Retained for backwards compatibility; prefer BULLET_SPLIT_RE_0W, which does
# not split hyphenated values.
UNICODE_BULLETS_RE_0W = re.compile(f"(?={BULLETS_PATTERN})(?<!{BULLETS_PATTERN})")
# Same zero-width split, but an ambiguous bullet counts only at the start of a line and
# only when whitespace follows it, so a hyphen or a minus sign is left alone. A Japanese
# bullet also counts only at the start of a line.
BULLET_SPLIT_RE_0W = re.compile(
    f"(?:(?={UNAMBIGUOUS_BULLETS_PATTERN})(?<!{UNAMBIGUOUS_BULLETS_PATTERN}))"
    f"|(?:(?:(?<=\\n)|\\A){NON_NEWLINE_WHITESPACE}"
    f"(?={QUALIFIED_AMBIGUOUS_BULLET}|{JAPANESE_BULLET}))",
)
# Splits only at the start of a line, whatever the glyph, so that "○", "*" and "·" inside a
# line stay: "・○○株式会社", "・トルク 10 N·m".
LINE_START_BULLET_SPLIT_RE_0W = re.compile(
    f"(?:(?<=\\n)|\\A){NON_NEWLINE_WHITESPACE}"
    f"(?={UNAMBIGUOUS_BULLETS_PATTERN}|{QUALIFIED_AMBIGUOUS_BULLET}|{JAPANESE_BULLET})"
)
JAPANESE_BULLET_LINE_RE = re.compile(f"(?:(?<=\\n)|\\A){NON_NEWLINE_WHITESPACE}{JAPANESE_BULLET}")
# The line break in a name that was wrapped before its "・": "トム" + "・ハンクス". Names are in
# katakana, full-width or half-width.
KATAKANA = "\u30a1-\u30fa\u30fc\uff66-\uff9f"
WRAPPED_KATAKANA_RE = re.compile(
    f"(?<=[{KATAKANA}]){NON_NEWLINE_WHITESPACE}\\r?\\n{NON_NEWLINE_WHITESPACE}"
    f"(?=[{''.join(JAPANESE_BULLETS)}][{KATAKANA}])"
)
UNAMBIGUOUS_BULLETS_RE = re.compile(UNAMBIGUOUS_BULLETS_PATTERN)
E_BULLET_PATTERN = re.compile(r"^e(?=\s)", re.MULTILINE)

# NOTE(klaijan) - Captures reference of format [1] or [i] or [a] at any point in the line.
REFERENCE_PATTERN = r"\[(?:[\d]+|[a-z]|[ivxlcdm])\]"
REFERENCE_PATTERN_RE = re.compile(REFERENCE_PATTERN)

ENUMERATED_BULLETS_RE = re.compile(r"(?:(?:\d{1,3}|[a-z][A-Z])\.?){1,3}")

EMAIL_HEAD_PATTERN = (
    r"(MIME-Version: 1.0(.*)?\n)?Date:.*\nMessage-ID:.*\nSubject:.*\nFrom:.*\nTo:.*"
)
EMAIL_HEAD_RE = re.compile(EMAIL_HEAD_PATTERN)

# Helps split text by paragraphs. There must be one newline, with potential whitespace
# (incluing \r and \n chars) on either side
PARAGRAPH_PATTERN = r"\s*\n\s*"

PARAGRAPH_PATTERN_RE = re.compile(
    f"((?:{UNAMBIGUOUS_BULLETS_PATTERN})|{PARAGRAPH_PATTERN})(?!{UNAMBIGUOUS_BULLETS_PATTERN}|$)",
)
DOUBLE_PARAGRAPH_PATTERN_RE = re.compile("(" + PARAGRAPH_PATTERN + "){2}")

# Captures all new line \n and keeps the \n as its own element,
# considers \n\n as two separate elements
LINE_BREAK = r"(?<=\n)"
LINE_BREAK_RE = re.compile(LINE_BREAK)

# NOTE(klaijan) - captures a line that does not ends with period (.)
ONE_LINE_BREAK_PARAGRAPH_PATTERN = r"^(?:(?!\.\s*$).)*$"
ONE_LINE_BREAK_PARAGRAPH_PATTERN_RE = re.compile(ONE_LINE_BREAK_PARAGRAPH_PATTERN)

# IP Address examples: ba23::58b5:2236:45g2:88h2, 10.0.2.01 or 68.183.71.12
# NOTE(Abhishek-B-R) - The digit lookarounds keep the octet ranges honest: without them
# "256.1.1.1" matched as "56.1.1.1" and "1234.5.6.7" as "234.5.6.7".
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d{2}|[1-9]?\d)"

# An IPv6 address has eight groups, or fewer when "::" stands for the zero groups left out.
_IPV6_GROUP = r"[0-9A-Fa-f]{1,4}"
_IPV6_FORMS = [
    rf"(?:{_IPV6_GROUP}:){{7}}(?:{_IPV6_GROUP}|:)",
    *(
        rf"(?:{_IPV6_GROUP}:){{{n}}}:(?:{_IPV6_GROUP}(?::{_IPV6_GROUP}){{0,{6 - n}}})?"
        for n in range(1, 7)
    ),
    rf"::{_IPV6_GROUP}(?::{_IPV6_GROUP}){{0,6}}",
]
# A label such as "IPv6:" or "source:" can end in characters that also look like part of an address,
# so it's recognized by the letter outside a-f before them.
_AFTER_LABEL = "|".join(rf"(?<=[G-Zg-z][0-9A-Fa-f]{{{n}}}:)" for n in range(1, 5))

# The boundaries reject part of a longer value, but allow an address right after a label. An address
# needs a digit, so that names in code such as "Ada::Cafe" don't match.
# In ":::80" the last colon separates the port from "::", so "::80" isn't an address there.
_NOT_A_PORT = r"(?!(?<=\W:)::)(?!(?<=^:)::)"
_IPV6_ADDRESS = (
    rf"(?:{_AFTER_LABEL}|(?<![\w.])(?<![0-9A-Fa-f:]:){_NOT_A_PORT})(?=[A-Fa-f:]*\d)"
    rf"(?:{'|'.join(_IPV6_FORMS)})(?:%\w+(?:-\w+)*(?:\.\d+){{0,2}})?(?!\w|:[\w:]|\.\d)"
)
IP_ADDRESS_PATTERN = (
    _IPV6_ADDRESS,
    rf"(?<!\d){_IPV4_OCTET}(?:\.{_IPV4_OCTET}){{3}}(?!\d)",
    "[a-z0-9]{4}::[a-z0-9]{4}:[a-z0-9]{4}:[a-z0-9]{4}:[a-z0-9]{4}%?[0-9]*",
)
IP_ADDRESS_PATTERN_RE = re.compile(f"({'|'.join(IP_ADDRESS_PATTERN)})")

IP_ADDRESS_NAME_PATTERN = r"[a-zA-Z0-9-]*\.[a-zA-Z]*\.[a-zA-Z]*"

# Mapi ID example: 32.88.5467.123
MAPI_ID_PATTERN = r"[0-9]*\.[0-9]*\.[0-9]*\.[0-9]*;"

# Date, time, timezone example: Fri, 26 Mar 2021 11:04:09 +1200
EMAIL_DATETIMETZ_PATTERN = (
    r"[A-Za-z]{3},(?:[ \t]+|\s)\d{1,2}\s[A-Za-z]{3}\s\d{4}\s\d{2}:\d{2}:\d{2}\s[+-]\d{4}"
)
EMAIL_DATETIMETZ_PATTERN_RE = re.compile(EMAIL_DATETIMETZ_PATTERN)

# NOTE - an apostrophe is part of the local part only after a letter or digit ("o'brien"), so the
# quotes around 'someone@example.com' are still left out.
EMAIL_ADDRESS_PATTERN = (
    r"[a-z0-9\.\-+_]++(?:(?<=[a-z0-9])'[a-z0-9\.\-+_]++)*+@[a-z0-9\.\-+_]+\.[a-z]+"
)
EMAIL_ADDRESS_PATTERN_RE = re.compile(EMAIL_ADDRESS_PATTERN)

# NOTE - in a string literal such as b'jane@example.com', E'jane@example.com' or the option value
# -f'jane@example.com' the first quote opens the literal, so what precedes it is not part of the
# address. Group 1 is the address in such a literal (its closing quote has to follow directly, or
# after escapes such as \r\n), group 2 any other address.
EMAIL_ADDRESS_EXTRACTION_PATTERN_RE = re.compile(
    r"(?<![a-z0-9\.\-+_'])(?:-[a-z]|[befnrtu]|br|rb|fr|rf|rt|tr)'"
    rf"((?>{EMAIL_ADDRESS_PATTERN}))(?=(?:\\[a-z])*'(?!\w))"
    rf"|({EMAIL_ADDRESS_PATTERN})"
)

ENDS_IN_PUNCT_PATTERN = r"[^\w\s]\Z"
ENDS_IN_PUNCT_RE = re.compile(ENDS_IN_PUNCT_PATTERN)

# NOTE(robinson) - Used to detect if text is in the expected "list of dicts"
# format for document elements
LIST_OF_DICTS_PATTERN = r"\A\s*\[\s*{?"


# (?s) dot all (including newline characters)
# \{(?=.*:) opening brace and at least one colon
# .*? any characters (non-greedy)
# (?:\}|$) non-capturing group that matches either the closing brace } or the end of
# the string to handle cases where the JSON is cut off
# | or
# \[(?s:.*?)\] matches the opening bracket [ in a JSON array and any characters inside the array
# (?:$|,|\]) non-capturing group that matches either the end of the string, a comma,
# or the closing bracket to handle cases where the JSON array is cut off
JSON_PATTERN = r"(?s)\{(?=.*:).*?(?:\}|$)|\[(?s:.*?)\](?:$|,|\])"


# taken from https://stackoverflow.com/a/3845829/12406158
VALID_JSON_CHARACTERS = r"[,:{}\[\]0-9.\-+Eaeflnr-u \n\r\t]"

# a query string character, stopping where a comma or semicolon separates the next URL
_IMAGE_QUERY_CHAR = r"(?:(?![,;]https?://)[a-z0-9\-._~%!$&*+,;=:@/?])"

IMAGE_URL_PATTERN = (
    r"(?i)https?://"
    r"(?:[a-z0-9$_@.&+!*\\(\\),%-])+"
    r"(?::\d+)?"  # optional port
    r"(?:/[a-z0-9$_@.&+!*\\(\\),%~-]*)*"
    # "webp" has to end the path. It does not in "main.webpack.js", "hero.webp.js",
    # "hero.webp!v2.js" or "static.webp.example.com", while a "." can end the sentence, a ")"
    # can close "url(...)" and a "," can separate the next URL
    r"\.(?:jpg|jpeg|png|gif|bmp|heic"
    r"|webp(?!(?:(?!,https?://)[.:_$&!*(,-])*[a-z0-9%/~@+]))"
    # optional query string, such as the signature of a signed URL. Brackets are kept only in
    # pairs, and it does not end in punctuation, which belongs to the surrounding text
    rf"(?:\?(?:{_IMAGE_QUERY_CHAR}|\({_IMAGE_QUERY_CHAR}*\)|\[{_IMAGE_QUERY_CHAR}*\])*"
    r"(?<![.,;:!?*]))?"
)

# NOTE(klaijan) - only supports one level numbered list for now
# e.g. 1. 2. 3. or 1) 2) 3), not 1.1 1.2 1.3
NUMBERED_LIST_PATTERN = r"^\d+(\.|\))\s(.+)"
NUMBERED_LIST_RE = re.compile(NUMBERED_LIST_PATTERN)
