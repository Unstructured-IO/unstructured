import datetime
import html
import re
from typing import List, Optional

from unstructured.nlp.patterns import (
    EMAIL_ADDRESS_EXTRACTION_PATTERN_RE,
    EMAIL_DATETIMETZ_PATTERN_RE,
    IMAGE_URL_PATTERN,
    IP_ADDRESS_NAME_PATTERN,
    IP_ADDRESS_PATTERN_RE,
    MAPI_ID_PATTERN,
    US_PHONE_NUMBERS_IN_TEXT_RE,
    US_PHONE_NUMBERS_RE,
)

# only ";"-terminated references, so "&copy=2" in a plain URL stays as written
_CHARACTER_REFERENCE_RE = re.compile(
    r"&(?:#[0-9]{1,8}|#[xX][0-9a-fA-F]{1,8}|[a-zA-Z][a-zA-Z0-9]{1,31});"
)


def _get_indexed_match(text: str, pattern: str, index: int = 0) -> re.Match:
    if not isinstance(index, int) or index < 0:
        raise ValueError(f"The index is {index}. Index must be a non-negative integer.")

    regex_match = None
    largest_index = -1
    for i, result in enumerate(re.finditer(pattern, text)):
        largest_index = i
        if i == index:
            regex_match = result
            break

    if regex_match is None:
        raise ValueError(
            f"Result with index {index} was not found. The largest index was {largest_index}."
        )

    return regex_match


def extract_text_before(text: str, pattern: str, index: int = 0, strip: bool = True) -> str:
    """Extracts texts that occurs before the specified pattern. By default, it will use
    the first occurrence of the pattern (index 0). Use the index kwarg to choose a different
    index.

    Input
    -----
    strip: If True, removes trailing whitespace from the extracted string
    """
    regex_match = _get_indexed_match(text, pattern, index)
    start, _ = regex_match.span()
    before_text = text[:start]
    return before_text.rstrip() if strip else before_text


def extract_text_after(text: str, pattern: str, index: int = 0, strip: bool = True) -> str:
    """Extracts texts that occurs before the specified pattern. By default, it will use
    the first occurrence of the pattern (index 0). Use the index kwarg to choose a different
    index.

    Input
    -----
    strip: If True, removes leading whitespace from the extracted string
    """
    regex_match = _get_indexed_match(text, pattern, index)
    _, end = regex_match.span()
    before_text = text[end:]
    return before_text.lstrip() if strip else before_text


def extract_email_address(text: str) -> List[str]:
    return [
        quoted or plain
        for quoted, plain in EMAIL_ADDRESS_EXTRACTION_PATTERN_RE.findall(text.lower())
    ]


def extract_ip_address(text: str) -> List[str]:
    """Extracts the IPv4 and IPv6 addresses in the text, in the order they appear."""
    return re.findall(IP_ADDRESS_PATTERN_RE, text)


def extract_ip_address_name(text: str) -> List[str]:
    return re.findall(IP_ADDRESS_NAME_PATTERN, text)


def extract_mapi_id(text: str) -> List[str]:
    mapi_ids = re.findall(MAPI_ID_PATTERN, text)
    mapi_ids = [mid.replace(";", "") for mid in mapi_ids]
    return mapi_ids


def extract_datetimetz(text: str) -> Optional[datetime.datetime]:
    for match in EMAIL_DATETIMETZ_PATTERN_RE.finditer(text):
        candidate = match.group()
        try:
            return datetime.datetime.strptime(candidate, "%a, %d %b %Y %H:%M:%S %z")
        except ValueError:
            # Only padded matches were previously skipped by the pattern.
            if not re.match(r"[A-Za-z]{3},[ \t]{2,}", candidate):
                raise
    return None


def extract_us_phone_number(text: str):
    """Extracts a US phone number from a section of text that includes a phone number. If there
    is no phone number present, the result will be an empty string.

    A number at the end of the text is preferred. Elsewhere in the text, the first number that has
    an area code and separated digit groups is returned.

    Example
    -------
    extract_us_phone_number("Phone Number: 215-867-5309") -> "215-867-5309"
    extract_us_phone_number("Call 215-867-5309 today.") -> "215-867-5309"
    """
    regex_match = US_PHONE_NUMBERS_RE.search(text) or US_PHONE_NUMBERS_IN_TEXT_RE.search(text)
    if regex_match is None:
        return ""

    start, end = regex_match.span()
    phone_number = text[start:end]
    return phone_number.strip()


def extract_ordered_bullets(text: str) -> tuple[str | None, str | None, str | None]:
    """Extract up to three parts of a leading ordered bullet.

    Each dot-separated part must be alphanumeric. The first part has at most two
    characters. A trailing dot is optional for multi-part bullets.

    Output
    -----
    tuple(section, sub_section, sub_sub_section): Each bullet partition
    is a string or None if not present.

    Example
    -------
    This is a very important point -> (None, None, None)
    1.1 This is a very important point -> ("1", "1", None)
    a.1 This is a very important point -> ("a", "1", None)
    """
    words = text.split(maxsplit=1)
    if not words or "." not in words[0]:
        return None, None, None

    parts = words[0].removesuffix(".").split(".")
    if len(parts[0]) > 2 or not all(part.isalnum() for part in parts):
        return None, None, None

    return (
        parts[0],
        parts[1] if len(parts) > 1 else None,
        parts[2] if len(parts) > 2 else None,
    )


def extract_image_urls_from_html(text: str) -> List[str]:
    # HTML writes characters such as "&" and quotes as references, e.g. "&amp;" and "&quot;"
    text = _CHARACTER_REFERENCE_RE.sub(lambda match: html.unescape(match.group()), text)
    return re.findall(IMAGE_URL_PATTERN, text)
