from __future__ import annotations

import copy
import os
import re
from typing import IO, Any, Callable, Literal

import regex

from unstructured.chunking import add_chunking_strategy
from unstructured.cleaners.core import (
    auto_paragraph_grouper,
    clean_bullets,
)
from unstructured.documents.coordinates import CoordinateSystem
from unstructured.documents.elements import (
    Address,
    Element,
    ElementMetadata,
    EmailAddress,
    Footer,
    Header,
    ListItem,
    NarrativeText,
    Text,
    Title,
)
from unstructured.file_utils.encoding import read_txt_file
from unstructured.file_utils.model import FileType
from unstructured.nlp.patterns import PARAGRAPH_PATTERN, UNICODE_BULLETS_RE
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.lang import detect_languages
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.text_type import (
    is_bulleted_text,
    is_email_address,
    is_possible_narrative_text,
    is_possible_numbered_list,
    is_possible_title,
    is_us_city_state_zip,
)
from unstructured.telemetry import partition_runtime_telemetry

# -- a sentence-final mark (Unicode Sentence_Terminal: ".", "!", "?", "۔", "؟", "।", "。", ...)
# -- optionally followed by closing brackets, quotes or whitespace --
SENTENCE_END_RE = regex.compile(r"\p{Sentence_Terminal}[\p{Pe}\p{Pf}\p{Pi}\"'\s]*\Z")


@partition_runtime_telemetry("txt")
@apply_metadata(FileType.TXT)
@add_chunking_strategy
def partition_text(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    encoding: str | None = None,
    text: str | None = None,
    paragraph_grouper: Callable[[str], str] | Literal[False] | None = None,
    detection_origin: str | None = "text",
    languages: list[str] | None = None,
    **kwargs: Any,
) -> list[Element]:
    """Partition a plain-text document into elements.

    To combine or split the resulting elements into chunks with a character limit, pass
    `chunking_strategy="basic"` and `max_characters`.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    encoding
        The encoding method used to decode the input bytes when drawn from `filename` or `file`.
        When omitted, the encoding is detected from the input.
    text
        The string representation of the .txt document.
    paragraph_grouper
        A function that takes and returns the document text before it is split into elements.
        By default, line breaks are grouped heuristically. Pass `False` to skip grouping and
        split the input at its existing line breaks.
    languages
        The languages present in the document, for use in language-aware element classification
        and `metadata.languages`. Only explicit language codes affect classification: when
        `languages` is omitted, empty or contains "auto" (which makes the other codes ignored, as
        for `metadata.languages`), elements are classified as English text, because language
        detection is unreliable on short text. `metadata.languages` is auto-detected in those
        cases. With explicit codes that don't include "eng", text of at most 12 words that does
        not end in a sentence-final mark is classified as a heading (`Title`) candidate rather
        than `NarrativeText`.
    """
    if text is not None and text.strip() == "" and not file and not filename:
        return []

    # -- Verify that only one of the arguments was provided --
    exactly_one(filename=filename, file=file, text=text)

    file_text = ""
    if filename is not None:
        encoding, file_text = read_txt_file(filename=filename, encoding=encoding)
    elif file is not None:
        encoding, file_text = read_txt_file(file=file, encoding=encoding)
    elif text is not None:
        file_text = str(text)

    # The splitters recognize LF only. A CR-only file (classic Mac text, and
    # some exporters) stayed one element and kept the CR characters. Convert
    # those CRs once, before grouping. LF and CRLF are left alone: CRLF already
    # breaks once, and a CR in text that also contains LF stays in the element.
    # A caller-supplied paragraph_grouper, including a custom line_split, still
    # sees the original characters.
    if (paragraph_grouper is None or paragraph_grouper is False) and "\n" not in file_text:
        file_text = file_text.replace("\r", "\n")

    if paragraph_grouper is False:
        pass
    elif paragraph_grouper is not None:
        file_text = paragraph_grouper(file_text)
    else:
        file_text = auto_paragraph_grouper(file_text)

    file_content = _split_by_paragraph(file_text)

    # -- classify with the caller's explicit language codes; without them (omitted, empty or any
    # -- list containing "auto", whose other codes `detect_languages` ignores), keep the English
    # -- default because detection is unreliable on short text, e.g. a heading and a short list --
    classification_languages = ["eng"]
    explicit_languages = [] if isinstance(languages, list) and "auto" in languages else languages
    if explicit_languages:
        detected_languages = detect_languages(text=file_text, languages=explicit_languages)
        if detected_languages:
            classification_languages = detected_languages

    elements: list[Element] = []
    metadata = ElementMetadata(
        last_modified=get_last_modified_date(filename) if filename else None,
    )
    metadata.detection_origin = detection_origin

    for ctext in file_content:
        ctext = ctext.strip()

        if ctext and not _is_empty_bullet(ctext):
            element = element_from_text(ctext, languages=classification_languages)
            element.metadata = copy.deepcopy(metadata)
            elements.append(element)

    return elements


def element_from_text(
    text: str,
    coordinates: tuple[tuple[float, float], ...] | None = None,
    coordinate_system: CoordinateSystem | None = None,
    languages: list[str] | None = None,
) -> Element:
    if _is_in_header_position(coordinates, coordinate_system):
        return Header(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif _is_in_footer_position(coordinates, coordinate_system):
        return Footer(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_bulleted_text(text):
        clean_text = clean_bullets(text)
        return ListItem(
            text=clean_text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_email_address(text):
        return EmailAddress(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_us_city_state_zip(text):
        return Address(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_possible_numbered_list(text):
        return ListItem(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_possible_narrative_text(
        text, languages=languages or ["eng"]
    ) and not _is_heading_without_english_checks(text, languages or ["eng"]):
        return NarrativeText(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    elif is_possible_title(text):
        return Title(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )
    else:
        return Text(
            text=text,
            coordinates=coordinates,
            coordinate_system=coordinate_system,
        )


# ================================================================================================
# HELPER FUNCTIONS
# ================================================================================================


def _get_height_percentage(
    coordinates: tuple[tuple[float, float], ...],
    coordinate_system: CoordinateSystem,
) -> float:
    avg_y = sum(coordinate[1] for coordinate in coordinates) / len(coordinates)
    return avg_y / coordinate_system.height


def _is_heading_without_english_checks(text: str, languages: list[str]) -> bool:
    """True when `text` looks like a heading and the English heading check does not run.

    `is_possible_narrative_text` tells a heading from a sentence with an English-only check
    (sentence count and verb), which runs only when "eng" is in `languages`. Without it, short
    headings such as "Table des matières" pass as narrative text. So for non-English
    classification, text of at most the title word limit that does not end in a sentence-final
    mark is treated as a heading candidate rather than narrative text.
    """
    if "eng" in languages:
        return False
    title_max_word_length = int(os.environ.get("UNSTRUCTURED_TITLE_MAX_WORD_LENGTH", 12))
    return len(text.split()) <= title_max_word_length and SENTENCE_END_RE.search(text) is None


def _is_empty_bullet(text: str) -> bool:
    """Checks if input text is an empty bullet."""
    return bool(UNICODE_BULLETS_RE.match(text) and len(text) == 1)


def _is_in_footer_position(
    coordinates: tuple[tuple[float, float], ...] | None,
    coordinate_system: CoordinateSystem | None,
    threshold: float = 0.93,
) -> bool:
    """Checks to see if the position of the text indicates that the text belongs
    to a footer."""
    if coordinates is None or coordinate_system is None:
        return False

    height_percentage = _get_height_percentage(coordinates, coordinate_system)
    return height_percentage > threshold


def _is_in_header_position(
    coordinates: tuple[tuple[float, float], ...] | None,
    coordinate_system: CoordinateSystem | None,
    threshold: float = 0.07,
) -> bool:
    """Checks to see if the position of the text indicates that the text belongs to a header."""
    if coordinates is None or coordinate_system is None:
        return False

    height_percentage = _get_height_percentage(coordinates, coordinate_system)
    return height_percentage < threshold


def _split_by_paragraph(file_text: str) -> list[str]:
    """Split text into paragraphs."""
    return re.split(PARAGRAPH_PATTERN, file_text.strip())
