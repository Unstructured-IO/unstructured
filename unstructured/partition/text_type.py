"""Provides functions for classifying text for Element selection during partitioning."""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Final, Iterator, List, Optional

from unstructured.cleaners.core import remove_punctuation
from unstructured.logger import trace_logger
from unstructured.nlp.english_words import ENGLISH_WORDS
from unstructured.nlp.patterns import (
    EMAIL_ADDRESS_PATTERN_RE,
    ENDS_IN_PUNCT_RE,
    NUMBERED_LIST_RE,
    UNICODE_BULLETS_RE,
    US_CITY_STATE_ZIP_RE,
    US_PHONE_NUMBERS_RE,
)
from unstructured.nlp.tokenize import pos_tag, sent_tokenize, word_tokenize

POS_VERB_TAGS: Final[List[str]] = ["VB", "VBG", "VBD", "VBN", "VBP", "VBZ"]
ENGLISH_WORD_SPLIT_RE = re.compile(r"[\s\-,.!?_\/]+")
NON_LOWERCASE_ALPHA_RE = re.compile(r"[^a-z]")


# NOTE(shlokbam): Vowel signs, viramas and anusvaras in Indic scripts such as Devanagari and
# Bengali are combining marks, not letters, so `"हिंदी".isalpha()` is False. Treat them as
# part of the word they belong to. A mark counts only when it is attached to a letter, so the
# variation selector (U+FE0F) and keycap (U+20E3) marks in emoji like "⭐️" and "1️⃣" do not.
# NOTE(mehdifanai): Persian and Indic orthographies also use a single word-internal zero-width
# non-joiner (U+200C) between morphemes or after a virama (e.g. "می‌روم", "کتاب‌ها"). Count a
# single U+200C only when it sits directly between a character that counted and a following letter.
def _iter_letter_flags(text: str) -> Iterator[bool]:
    """Yield, for each non-space character of `text`, whether it counts as a letter.

    A letter counts. A combining mark (Unicode category M*) counts only when the previous
    non-space character in the same word counted. A single word-internal zero-width non-joiner
    (U+200C) counts only between a character that counted and a following letter. Anything else
    does not count. Only two flags are kept, so memory use does not grow with the length of `text`.
    """
    category = unicodedata.category
    counts = False
    pending_zwnj = False
    for char in text:
        if char.isspace():
            if pending_zwnj:
                yield False
                pending_zwnj = False
            counts = False
            continue
        if char.isalpha():
            if pending_zwnj:
                yield True
                pending_zwnj = False
            counts = True
        elif pending_zwnj:
            yield False
            pending_zwnj = False
            counts = False
        elif char == "\u200c" and counts:
            pending_zwnj = True
            counts = False
            continue
        elif category(char)[0] != "M":
            counts = False
        yield counts
    if pending_zwnj:
        yield False


def _is_word(token: str) -> bool:
    """True if `token` is letters, attached combining marks, and single word-internal ZWNJs,
    starting with a letter."""
    flags = _iter_letter_flags(token)
    return next(flags, False) and all(flags)


def _is_capitalized(word: str) -> bool:
    """True if `word` is title-case or all caps, ignoring combining marks and ZWNJs.

    `str.istitle()` treats combining marks and U+200C as uncased, so a decomposed (NFD) "École"
    or a ligature-split word would not count as title-case while the plain word does.
    """
    if not word.isalpha():
        word = "".join(
            char for char in word if char != "\u200c" and unicodedata.category(char)[0] != "M"
        )
    return word.istitle() or word.isupper()


def is_possible_narrative_text(
    text: str,
    cap_threshold: float = 0.5,
    non_alpha_threshold: float = 0.5,
    languages: List[str] = ["eng"],
    language_checks: bool = False,
) -> bool:
    """Checks to see if the text passes all of the checks for a narrative text section.
    You can change the cap threshold using the cap_threshold kwarg or the
    NARRATIVE_TEXT_CAP_THRESHOLD environment variable. The environment variable takes
    precedence over the kwarg.

    Parameters
    ----------
    text
        The input text to check
    cap_threshold
        The percentage of capitalized words necessary to disqualify the segment as narrative
    non_alpha_threshold
        The minimum proportion of alpha characters the text needs to be considered
        narrative text
    languages
        The list of languages present in the document. Defaults to ["eng"] for English
    language_checks
        If True, conducts checks that are specific to the chosen language. Turn on for more
        accurate partitioning and off for faster processing.
    """
    _language_checks = os.environ.get("UNSTRUCTURED_LANGUAGE_CHECKS")
    if _language_checks is not None:
        language_checks = _language_checks.lower() == "true"

    if len(text) == 0:
        trace_logger.detail("Not narrative. Text is empty.")  # type: ignore
        return False

    if text.isnumeric():
        trace_logger.detail(f"Not narrative. Text is all numeric:\n\n{text}")  # type: ignore
        return False

    if "eng" in languages and language_checks and not contains_english_word(text):
        return False

    # -- Cheap character scan first: `exceeds_cap_ratio` runs the spaCy pipeline, and both checks
    # -- only ever return False, so their order doesn't change the result. --
    non_alpha_threshold = float(
        os.environ.get("UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD", non_alpha_threshold),
    )
    if under_non_alpha_ratio(text, threshold=non_alpha_threshold):
        return False

    # NOTE(robinson): it gets read in from the environment as a string so we need to
    # cast it to a float
    cap_threshold = float(
        os.environ.get("UNSTRUCTURED_NARRATIVE_TEXT_CAP_THRESHOLD", cap_threshold),
    )
    if exceeds_cap_ratio(text, threshold=cap_threshold):
        trace_logger.detail(f"Not narrative. Text exceeds cap ratio {cap_threshold}:\n\n{text}")  # type: ignore # noqa: E501
        return False

    if "eng" in languages and (sentence_count(text, 3) < 2) and (not contains_verb(text)):
        trace_logger.detail(f"Not narrative. Text does not contain a verb:\n\n{text}")  # type: ignore # noqa: E501
        return False

    return True


def is_possible_title(
    text: str,
    sentence_min_length: int = 5,
    title_max_word_length: int = 12,
    non_alpha_threshold: float = 0.5,
    languages: List[str] = ["eng"],
    language_checks: bool = False,
) -> bool:
    """Checks to see if the text passes all of the checks for a valid title.

    Parameters
    ----------
    text
        The input text to check
    sentence_min_length
        The minimum number of words required to consider a section of text a sentence
    title_max_word_length
        The maximum number of words a title can contain
    non_alpha_threshold
        The minimum number of alpha characters the text needs to be considered a title
    languages
        The list of languages present in the document. Defaults to ["eng"] for English
    language_checks
        If True, conducts checks that are specific to the chosen language. Turn on for more
        accurate partitioning and off for faster processing.
    """
    _language_checks = os.environ.get("UNSTRUCTURED_LANGUAGE_CHECKS")
    if _language_checks is not None:
        language_checks = _language_checks.lower() == "true"

    if len(text) == 0:
        trace_logger.detail("Not a title. Text is empty.")  # type: ignore
        return False

    if text.isupper() and ENDS_IN_PUNCT_RE.search(text) is not None:
        return False

    title_max_word_length = int(
        os.environ.get("UNSTRUCTURED_TITLE_MAX_WORD_LENGTH", title_max_word_length),
    )
    # NOTE(robinson) - splitting on spaces here instead of word tokenizing because it
    # is less expensive and actual tokenization doesn't add much value for the length check
    if len(text.split(" ")) > title_max_word_length:
        return False

    non_alpha_threshold = float(
        os.environ.get("UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD", non_alpha_threshold),
    )
    if under_non_alpha_ratio(text, threshold=non_alpha_threshold):
        return False

    # NOTE(robinson) - Prevent flagging salutations like "To My Dearest Friends," as titles
    if text.endswith((",", "\u060c")):
        return False

    if "eng" in languages and not contains_english_word(text) and language_checks:
        return False

    if text.isnumeric():
        trace_logger.detail(f"Not a title. Text is all numeric:\n\n{text}")  # type: ignore
        return False

    # NOTE(robinson) - The min length is to capture content such as "ITEM 1A. RISK FACTORS"
    # that sometimes get tokenized as separate sentences due to the period, but are still
    # valid titles
    if sentence_count(text, min_length=sentence_min_length) > 1:
        trace_logger.detail(  # type: ignore
            f"Not a title. Text is longer than {sentence_min_length} sentences:\n\n{text}",
        )
        return False

    return True


def is_nlp_candidate(text: str) -> bool:
    """False when both the narrative-text and title checks reject `text` before reaching spaCy.

    Lets a caller leave such text out of an NLP batch. This only decides what is worth batching,
    not how text is classified. It mirrors the default arguments of `is_possible_narrative_text`
    and `is_possible_title`, along with the environment variables that override them.
    """
    if not text or text.isnumeric():
        return False
    try:
        narrative_threshold = float(
            os.environ.get("UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD", 0.5)
        )
        title_threshold = float(os.environ.get("UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD", 0.5))
        title_max_word_length = int(os.environ.get("UNSTRUCTURED_TITLE_MAX_WORD_LENGTH", 12))
    except ValueError:
        # -- Leave an invalid setting to the check that uses it, which may not run for this text --
        return True
    language_checks = os.environ.get("UNSTRUCTURED_LANGUAGE_CHECKS", "").lower() == "true"
    if language_checks and not contains_english_word(text):
        return False
    if not under_non_alpha_ratio(text, threshold=narrative_threshold):
        return True

    # -- Only the title check can still reach spaCy, and only when its threshold is lower --
    if title_threshold >= narrative_threshold or under_non_alpha_ratio(
        text, threshold=title_threshold
    ):
        return False
    return not (
        text.endswith((",", "\u060c"))
        or len(text.split(" ")) > title_max_word_length
        or (text.isupper() and ENDS_IN_PUNCT_RE.search(text) is not None)
    )


def is_bulleted_text(text: str) -> bool:
    """Checks to see if the section of text is part of a bulleted list."""
    return UNICODE_BULLETS_RE.match(text.strip()) is not None


def contains_us_phone_number(text: str) -> bool:
    """Checks to see if a section of text contains a US phone number.

    Example
    -------
    contains_us_phone_number("867-5309") -> True
    """
    return US_PHONE_NUMBERS_RE.search(text.strip()) is not None


def contains_verb(text: str) -> bool:
    """Use a POS tagger to check if a segment contains verbs. If the section does not have verbs,
    that indicates that it is not narrative text."""
    if text.isupper():
        text = text.lower()

    pos_tags = pos_tag(text)
    return any(tag in POS_VERB_TAGS for _, tag in pos_tags)


def contains_english_word(text: str) -> bool:
    """Checks to see if the text contains an English word."""
    text = text.lower()
    words = ENGLISH_WORD_SPLIT_RE.split(text)
    for word in words:
        # NOTE(Crag): Remove any non-lowercase alphabetical
        # characters.  These removed chars will usually be trailing or
        # leading characters not already matched in ENGLISH_WORD_SPLIT_RE.
        # The possessive case is also generally ok:
        #   "beggar's" -> "beggars" (still an english word)
        # and of course:
        #   "'beggars'"-> "beggars" (also still an english word)
        word = NON_LOWERCASE_ALPHA_RE.sub("", word)
        if len(word) > 1 and word in ENGLISH_WORDS:
            return True
    return False


def sentence_count(text: str, min_length: Optional[int] = None) -> int:
    """Checks the sentence count for a section of text. Titles should not be more than one
    sentence.

    Parameters
    ----------
    text
        The string of the text to count
    min_length
        The min number of words a section needs to be for it to be considered a sentence.
    """
    sentences = sent_tokenize(text)
    count = 0
    if min_length:
        trace_detail = trace_logger.detail  # type: ignore
        for sentence in sentences:
            stripped = remove_punctuation(sentence)
            # Fast token count after punctuation is removed: just split on whitespace
            word_count = sum(1 for token in stripped.split() if token != ".")
            if word_count < min_length:
                trace_detail(
                    f"Sentence does not exceed {min_length} word tokens, it will not count toward "
                    "sentence count.\n"
                    f"{stripped}",
                )
                continue
            count += 1
    else:
        for sentence in sentences:
            count += 1
    return count


def under_non_alpha_ratio(text: str, threshold: float = 0.5):
    """Checks if the proportion of letters in the text snippet is under a given
    threshold. This helps prevent text like "-----------BREAK---------" from being tagged
    as a title or narrative text. The ratio does not count spaces.

    Parameters
    ----------
    text
        The input string to test
    threshold
        If the proportion of letters is below this threshold, the function
        returns True. Empty and whitespace-only text returns False.
    """
    if not text:
        return False

    alpha_count = 0
    total_count = 0
    for counts in _iter_letter_flags(text):
        total_count += 1
        alpha_count += counts

    return ((alpha_count / total_count) < threshold) if total_count > 0 else False


def exceeds_cap_ratio(text: str, threshold: float = 0.5) -> bool:
    """Checks the title ratio in a section of text. If a sufficient proportion of the words
    are capitalized, that can be indicated on non-narrative text (i.e. "1A. Risk Factors").

    Parameters
    ----------
    text
        The input string to test
    threshold
        If the percentage of words beginning with a capital letter exceeds this threshold,
        the function returns True
    """
    # NOTE(robinson) - Currently limiting this to only sections of text with one sentence.
    # The assumption is that sections with multiple sentences are not titles.
    if sentence_count(text, 3) > 1:
        return False

    if text.isupper():
        return True

    # NOTE(jay-ylee) - The word_tokenize function also recognizes and separates special characters
    # into one word, causing problems with ratio measurement.
    # Therefore, only words consisting of alphabets are used to measure the ratio.
    # ex. world_tokenize("ITEM 1. Financial Statements (Unaudited)")
    #     = ['ITEM', '1', '.', 'Financial', 'Statements', '(', 'Unaudited', ')'],
    # however, "ITEM 1. Financial Statements (Unaudited)" is Title, not NarrativeText
    tokens = [tk for tk in word_tokenize(text) if _is_word(tk)]

    # NOTE(jay-ylee) - If word_tokenize(text) is empty, return must be True to
    # avoid being misclassified as Narrative Text.
    if len(tokens) == 0:
        return True

    capitalized = sum([_is_capitalized(word) for word in tokens])
    ratio = capitalized / len(tokens)
    return ratio > threshold


def is_us_city_state_zip(text: str) -> bool:
    """Checks if the given text is in the format of US city/state/zip code.

    Examples
    --------
    Doylestown, PA 18901
    Doylestown, Pennsylvania, 18901
    DOYLESTOWN, PENNSYLVANIA 18901
    """
    return US_CITY_STATE_ZIP_RE.fullmatch(text.strip()) is not None


def is_email_address(text: str) -> bool:
    """Check if the given text is the email address"""
    return EMAIL_ADDRESS_PATTERN_RE.fullmatch(text.strip()) is not None


def is_possible_numbered_list(text: str) -> bool:
    """Checks to see if the text is a potential numbered list."""
    return NUMBERED_LIST_RE.match(text.strip()) is not None
