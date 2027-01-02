import tracemalloc
import unicodedata
from unittest.mock import patch

import pytest

from test_unstructured.nlp.mock_nlp import (
    mock_pos_tag,
    mock_sent_tokenize,
    mock_word_tokenize,
)
from unstructured.partition import text_type


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "ITEM 5(a).: MARKET FOR REGISTRANT’S COMMON EQUITY, RELATED STOCKHOLDER MATTERS AND "
            "ISSUER PURCHASES OF EQUITY SECURITIES",
            False,
        ),
        (
            "Item 5(a).: Market For Registrant’s Common Equity, Related Stockholder Matters and "
            "Issuer Purchases of Equity Securities",
            False,
        ),
        (
            "There is a market for registrant’s common equity, related stockholder matters and "
            "issuer purchases of equity securities.",
            True,
        ),
    ],
)
def test_headings_are_not_narrative_text(text, expected):
    assert text_type.is_possible_narrative_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ask the teacher for an apple.", True),
        ("Ask Me About Intellectual Property", False),  # Exceeds the cap threshold
        ("7", False),  # Fails because it is numeric
        ("intellectual property", False),  # Fails because it does not contain a verb
        ("Dal;kdjfal adawels adfjwalsdf. Addad jaja fjawlek", False),
        ("---------------Aske the teacher for an apple----------", False),  # Too many non-alpha
        ("", False),  # Doesn't have english words  # Fails because it is empty
    ],
)
def test_is_possible_narrative_text(text, expected, monkeypatch):
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setattr(text_type, "pos_tag", mock_pos_tag)
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_LANGUAGE_CHECKS", "true")
    is_possible_narrative = text_type.is_possible_narrative_text(text, cap_threshold=0.3)
    assert is_possible_narrative is expected


@pytest.mark.parametrize(
    "text",
    ["----------------------------------------", "$ 1,234.56 $ 7,890.12", "*** === +++ ###"],
)
def test_is_possible_narrative_text_rejects_low_alpha_text_without_nlp(text, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("low-alpha text should be rejected before the NLP pipeline runs")

    monkeypatch.setattr(text_type, "word_tokenize", fail)
    monkeypatch.setattr(text_type, "pos_tag", fail)
    monkeypatch.setattr(text_type, "sent_tokenize", fail)

    assert text_type.is_possible_narrative_text(text) is False


def test_narrative_text_language_checks():
    # NOTE(robinson) - This is true because we don't check english vocab if language checks
    # are set to False
    text = "Dal;kdjfal adawels adfjwalsdf. Addad jaja fjawlek"
    assert text_type.is_possible_narrative_text(text, language_checks=True) is False


def test_text_type_handles_non_english_examples(monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_LANGUAGE_CHECKS", "true")
    narrative_text = "Я говорю по-русски. Вы тоже?"
    title = "Риски"

    assert text_type.is_possible_narrative_text(narrative_text, languages=["eng"]) is False
    assert text_type.is_possible_narrative_text(narrative_text, languages=[]) is True

    assert text_type.is_possible_narrative_text(title, languages=["eng"]) is False
    assert text_type.is_possible_narrative_text(title, languages=[]) is False

    assert text_type.is_possible_title(title, languages=["eng"]) is False
    assert text_type.is_possible_title(title, languages=[]) is True


def test_text_type_handles_multi_language_examples(monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_LANGUAGE_CHECKS", "true")
    narrative_text = "Я говорю по-русски. Вы тоже? 不，我不会说俄语。"
    title = "Риски (Riesgos)"

    assert text_type.is_possible_narrative_text(narrative_text, languages=["eng"]) is False
    assert text_type.is_possible_narrative_text(narrative_text, languages=["chi", "rus"]) is True
    assert text_type.is_possible_narrative_text(narrative_text, languages=[]) is True

    assert text_type.is_possible_narrative_text(title, languages=["eng"]) is False
    assert text_type.is_possible_narrative_text(title, languages=["spa", "rus"]) is False
    assert text_type.is_possible_narrative_text(title, languages=[]) is False

    assert text_type.is_possible_title(title, languages=["eng"]) is False
    assert text_type.is_possible_title(title, languages=["spa", "rus"]) is True
    assert text_type.is_possible_title(title, languages=[]) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Intellectual Property", True),  # Fails because it exceeds the cap threshold
        (
            "Ask the teacher for an apple. You might a gold star.",
            False,
        ),  # Too many sentences
        ("7", False),  # Fails because it is numeric
        ("", False),  # Fails because it is empty
        ("ITEM 1A. RISK FACTORS", True),  # Two "sentences", but both are short
        ("To My Dearest Friends,", False),  # Ends with a comma
        ("BTAR ADFJA L", False),  # Doesn't have english words
        ("ITEM 1A. RISK FACTORS " * 15, False),  # Title is too long
        ("/--------BREAK-------/", False),  # Contains too many non-alpha characters
        ("1.A.RISKS", True),  # Tests that "RISKS" gets flagged as an english word
        ("1. Unstructured Technologies", True),  # Make sure we're English words :-)
        ("Big/Brown/Sheet", True),
        ("LOOK AT THIS IT IS CAPS BUT NOT A TITLE.", False),
    ],
)
def test_is_possible_title(text, expected, monkeypatch):
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_LANGUAGE_CHECKS", "true")
    assert text_type.is_possible_title(text) is expected


def test_title_language_checks():
    # NOTE(robinson) - This is true because we don't check english vocab if language checks
    # are set to False
    text = "BTAR ADFJA L"
    assert text_type.is_possible_narrative_text(text, language_checks=True) is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("8675309", True),
        ("+1 867-5309", True),
        ("2158675309", True),
        ("+12158675309", True),
        ("867.5309", True),
        ("1-800-867-5309", True),
        ("1(800)-867-5309", True),
        ("Tel: 1(800)-867-5309", True),
    ],
)
def test_contains_us_phone_number(text, expected):
    has_phone_number = text_type.contains_us_phone_number(text)
    assert has_phone_number is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("• This is a fine point!", True),
        (" • This is a fine point!", True),  # Has an extra space in front of the bullet
        ("‣ This is a fine point!", True),
        ("⁃ This is a fine point!", True),
        ("⁌ This is a fine point!", True),
        ("⁍ This is a fine point!", True),
        ("∙ This is a fine point!", True),
        ("○ This is a fine point!", True),
        ("● This is a fine point!", True),
        ("◘ This is a fine point!", True),
        ("◦  This is a fine point!", True),
        ("☙ This is a fine point!", True),
        ("❥ This is a fine point!", True),
        ("❧ This is a fine point!", True),
        ("⦾ This is a fine point!", True),
        ("⦿ This is a fine point!", True),
        ("  This is a fine point!", True),
        ("* This is a fine point!", True),
        ("- This is a fine point!", True),
        ("– This is a fine point!", True),  # EN DASH followed by a space
        ("-", True),  # a lone dash is an empty bullet
        ("-123.45", False),  # a minus sign, not a bullet
        ("–10 °C", False),  # ditto, EN DASH
        ("-item", False),  # a bullet is separated from the item it introduces
        ("•item", True),  # unambiguous glyphs need no separator
        ("This is NOT a fine point!", False),  # No bullet point
        ("I love morse code! ● ● ● --- ● ● ●", False),  # Not at the beginning
        ("----------------------------", False),  # Too long
    ],
)
def test_is_bulletized_text(text, expected):
    assert text_type.is_bulleted_text(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ask the teacher for an apple", True),
        ("Intellectual property", False),
        ("THIS MESSAGE WAS APPROVED", True),
    ],
)
def test_contains_verb(text, expected, monkeypatch):
    has_verb = text_type.contains_verb(text)
    assert has_verb is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("PARROT BEAK", True),
        ("Parrot Beak", True),
        ("parrot beak", True),
        ("parrot!", True),
        ("?parrot", True),
        ("zombie?parrot", True),
        ("notaWordHa 'parrot'", True),
        ("notaWordHa'parrot'", False),
        ('notaWordHa "parrot,"', True),
        ("daljdf adlfajldj ajadfa", False),
        ("BTAR ADFJA L", False),
        ("Unstructured Technologies", True),
        ("1.A.RISKS", True),  # Test crammed together words get picked up
        ("Big/Brown/Sheep", True),
    ],
)
def test_contains_english_word(text, expected, monkeypatch):
    assert text_type.contains_english_word(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Intellectual Property in the United States", True),
        ("Intellectual property helps incentivize innovation.", False),
        ("THIS IS ALL CAPS. BUT IT IS TWO SENTENCES.", False),
        ("LOOK AT THIS IT IS CAPS BUT NOT A TITLE.", True),
        ("This Has All Caps. It's Weird But Two Sentences", False),
        ("The Business Report is expected within 6 hours of closing", False),
        ("", True),
    ],
)
def test_contains_exceeds_cap_ratio(text, expected, monkeypatch):
    assert text_type.exceeds_cap_ratio(text) is expected


def test_set_caps_ratio_with_environment_variable(monkeypatch):
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_NARRATIVE_TEXT_CAP_THRESHOLD", str(0.8))

    text = "All The King's Horses. And All The King's Men."
    with patch.object(text_type, "exceeds_cap_ratio", return_value=False) as mock_exceeds:
        text_type.is_possible_narrative_text(text)

    mock_exceeds.assert_called_once_with(text, threshold=0.8)


def test_set_title_non_alpha_threshold_with_environment_variable(monkeypatch):
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD", str(0.8))

    text = "/--------------- All the king's horses----------------/"
    with patch.object(text_type, "under_non_alpha_ratio", return_value=False) as mock_exceeds:
        text_type.is_possible_title(text)

    mock_exceeds.assert_called_once_with(text, threshold=0.8)


def test_set_narrative_text_non_alpha_threshold_with_environment_variable(monkeypatch):
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD", str(0.8))

    text = "/--------------- All the king's horses----------------/"
    with patch.object(text_type, "under_non_alpha_ratio", return_value=False) as mock_exceeds:
        text_type.is_possible_narrative_text(text)

    mock_exceeds.assert_called_once_with(text, threshold=0.8)


@pytest.mark.parametrize(
    ("text", "threshold", "expected"),
    [
        # -- 2 of 10 non-space characters are letters --
        ("ab12345678", 0.1, False),
        ("ab12345678", 0.3, True),
        # -- 8 of 10 non-space characters are letters --
        ("abcdefgh12", 0.5, False),
        ("abcdefgh12", 0.9, True),
    ],
)
def test_under_non_alpha_ratio_compares_the_letter_proportion_with_threshold(
    text: str, threshold: float, expected: bool
):
    assert text_type.under_non_alpha_ratio(text, threshold=threshold) is expected


def test_set_title_max_word_length_with_environment_variable(monkeypatch):
    monkeypatch.setattr(text_type, "word_tokenize", mock_word_tokenize)
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    monkeypatch.setenv("UNSTRUCTURED_TITLE_MAX_WORD_LENGTH", str(5))

    text = "Intellectual Property in the United States"
    assert text_type.is_possible_narrative_text(text) is False


def test_sentence_count(monkeypatch):
    monkeypatch.setattr(text_type, "sent_tokenize", mock_sent_tokenize)
    text = "Hi my name is Matt. I work with Crag."
    assert text_type.sentence_count(text) == 2


def test_item_titles():
    text = "ITEM 1(A). THIS IS A TITLE"
    assert text_type.sentence_count(text, 3) < 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Doylestown, PA 18901", True),
        ("DOYLESTOWN, PENNSYLVANIA, 18901", True),
        ("DOYLESTOWN, PENNSYLVANIA 18901", True),
        ("Doylestown, Pennsylvania 18901", True),
        ("     Doylestown, Pennsylvania 18901", True),
        ("Birmingham, AL 35203", True),
        ("Montgomery, Alabama 36104", True),
        ("Cheyenne, WY 82001", True),
        ("Cheyenne, Wyoming 82001", True),
        ("Washington, DC 20549", True),
        ("Washington, D.C. 20549", True),
        ("WASHINGTON, D.C., 20549-1234", True),
        ("O'Fallon, MO 63366", True),
        ("Coeur d’Alene, Idaho 83814", True),
        ("The Business Report is expected within 6 hours of closing", False),
        ("Doylestown, PA 18901 is where the team met last spring.", False),
        ("Birmingham, AL 35203 and then keep going", False),
        ("Washington, D.C. 20549 is where the SEC is.", False),
        ("", False),
    ],
)
def test_is_us_city_state_zip(text, expected):
    assert text_type.is_us_city_state_zip(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("fake@gmail.com", True),
        ("Fake@gmail.com", False),
        ("fake.gmail.@gmail.com", True),
        ("miles.o'brien@example.com", True),
        ("-'fake@gmail.com", False),
        ("fake.gmail@.@gmail.com", False),
        ("     fake@gmail.com", True),
        ("fak!/$e@gmail.com", False),
        ("", False),
        ("fake@gmail.com is where the invoices go", False),
        ("fake@gmail.com, fake@yahoo.com", False),
    ],
)
def test_is_email_address(text, expected):
    assert text_type.is_email_address(text) is expected


def test_under_non_alpha_ratio_zero_divide():
    # Threw an error before changes
    text_type.under_non_alpha_ratio(" ")


# -- Hindi and Bengali: vowel signs are Unicode combining marks, not letters, and the danda (।)
# -- ends a sentence. --
HINDI_PARAGRAPHS = [
    "भारत एक विशाल देश है। इसकी राजधानी नई दिल्ली है।",
    "हिंदी सबसे अधिक बोली जाने वाली भाषा है। गंगा पवित्र नदी है।",
    "हिमालय उत्तर में स्थित है। वह बहुत ऊँचा है।",
    "मुंबई देश की आर्थिक राजधानी मानी जाती है। यहाँ फिल्में बनती हैं।",
    "दिल्ली में सरकार की बैठकें होती हैं। संसद भी यहीं है।",
    "किसान खेतों में मेहनत करते हैं। वे अनाज उगाते हैं।",
]
BENGALI_PARAGRAPHS = [
    "বাংলা একটি সুন্দর ভাষা। এটি অনেক মানুষ বলে।",
    "কলকাতা পশ্চিমবঙ্গের রাজধানী। এখানে অনেক মানুষ থাকে।",
    "রবীন্দ্রনাথ ঠাকুর নোবেল পুরস্কার পেয়েছিলেন। তিনি কবি ছিলেন।",
]


def test_under_non_alpha_ratio_counts_vowel_signs_as_letters():
    # -- "हिंदी" is 2 base letters and 3 combining marks --
    assert text_type.under_non_alpha_ratio("हिंदी") is False


@pytest.mark.parametrize("text", HINDI_PARAGRAPHS + BENGALI_PARAGRAPHS)
def test_under_non_alpha_ratio_is_false_for_hindi_and_bengali_paragraphs(text):
    assert text_type.under_non_alpha_ratio(text) is False


def test_exceeds_cap_ratio_is_false_for_a_hindi_sentence_whose_words_all_have_vowel_signs():
    assert text_type.exceeds_cap_ratio("हिंदी सबसे अधिक बोली जाने वाली भाषा है।") is False


@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Rapport Général Détaillé", True),
        ("École Supérieure", True),
        ("RAPPORT GÉNÉRAL DÉTAILLÉ", True),
        ("Le rapport général est détaillé", False),
        # -- caseless script: never capitalized --
        ("हिंदी सबसे अधिक बोली जाने वाली भाषा है।", False),
    ],
)
def test_exceeds_cap_ratio_is_the_same_for_composed_and_decomposed_accents(text, expected, form):
    assert text_type.exceeds_cap_ratio(unicodedata.normalize(form, text)) is expected


def test_sentence_count_splits_hindi_sentences_on_danda():
    text = "हिंदी सबसे अधिक बोली जाने वाली भाषा है। गंगा पवित्र नदी है।"
    assert text_type.sentence_count(text) == 2


@pytest.mark.parametrize("text", HINDI_PARAGRAPHS + BENGALI_PARAGRAPHS)
def test_is_possible_narrative_text_for_hindi_and_bengali_paragraphs(text):
    assert text_type.is_possible_narrative_text(text) is True


@pytest.mark.parametrize("text", ["हिंदी", "परिचय"])
def test_is_possible_title_for_short_hindi_headings(text):
    assert text_type.is_possible_title(text) is True


# -- Emoji carry combining marks too: U+FE0F (variation selector, Mn) and U+20E3 (keycap, Me).
# -- They are not attached to a letter, so they do not count as letters. --
EMOJI_LINES = ["⭐️⭐️⭐️⭐️⭐️", "1️⃣ 2️⃣ 3️⃣", "✅️ ✅️ ✅️", "⚠️"]


@pytest.mark.parametrize("text", EMOJI_LINES)
def test_under_non_alpha_ratio_does_not_count_emoji_marks_as_letters(text):
    assert text_type.under_non_alpha_ratio(text) is True


@pytest.mark.parametrize("text", EMOJI_LINES)
def test_is_possible_title_is_false_for_emoji_lines(text):
    assert text_type.is_possible_title(text) is False


def test_letter_checks_use_bounded_memory_on_long_input():
    # -- about 5 MB of mixed Hindi, Latin with combining accents, emoji and punctuation --
    unit = "हिंदी सबसे अधिक बोली जाने वाली भाषा है। Café e\u0301 ⭐️ 1️⃣ 42, — "
    text = unit * (5_000_000 // len(unit.encode()))
    word = "हिंदी" * 200_000

    tracemalloc.start()
    try:
        ratio_result = text_type.under_non_alpha_ratio(text)
        word_result = text_type._is_word(word)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert ratio_result is False
    assert word_result is True
    assert peak < 100_000


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        ("This is a sentence.", {}, True),
        ("Applicant Details", {}, True),
        ("$ 1,234.00 (5.2%)", {}, False),
        ("123456", {}, False),
        ("", {}, False),
        ("$ 1,234.00 a", {"UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD": "0"}, True),
        ("$ 1,234.00 a", {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0"}, True),
        # -- letters make up 5 of 9 characters, so only the title check can reach spaCy --
        ("Total 12 34", {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0.8"}, True),
        ("Total 12 34,", {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0.8"}, False),
        ("Total 12 34\u060c", {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0.8"}, False),
        ("دوستان عزیز من،", {}, True),
        ("TOTAL 12 34.", {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0.8"}, False),
        ("Total 12 34 " * 5, {"UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD": "0.8"}, False),
        ("Total 12 34", {"UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD": "0.8"}, True),
        ("Zxqv wvutq", {"UNSTRUCTURED_LANGUAGE_CHECKS": "true"}, False),
        ("Zxqv wvutq", {"UNSTRUCTURED_LANGUAGE_CHECKS": "false"}, True),
    ],
)
def test_is_nlp_candidate_agrees_with_the_checks_that_run_spacy(text, env, expected, monkeypatch):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with patch.object(text_type, "sent_tokenize", return_value=[text]) as sent_tokenize:
        text_type.is_possible_narrative_text(text)
        text_type.is_possible_title(text)

    assert sent_tokenize.called is expected
    assert text_type.is_nlp_candidate(text) is expected


@pytest.mark.parametrize(
    "name",
    [
        "UNSTRUCTURED_NARRATIVE_TEXT_NON_ALPHA_THRESHOLD",
        "UNSTRUCTURED_TITLE_NON_ALPHA_THRESHOLD",
        "UNSTRUCTURED_TITLE_MAX_WORD_LENGTH",
    ],
)
def test_is_nlp_candidate_leaves_an_invalid_threshold_to_the_checks(name, monkeypatch):
    monkeypatch.setenv(name, "not a number")

    assert text_type.is_nlp_candidate("This is a sentence.") is True


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("می‌روم", True),
        ("کتاب‌ها", True),
        ("دانش‌آموزان", True),
        ("کتاب‌هایشان", True),
        ("می‌خوانند", True),
        ("کتاب‌های‌شان", True),
        ("خانهٔ‌مان", True),
        ("क्\u200cष", True),
        # -- leading, trailing, isolated, repeated, or non-letter-adjacent ZWNJ is rejected --
        ("\u200cکتاب", False),
        ("کتاب\u200c", False),
        ("\u200c", False),
        ("\u200c\u200c\u200c", False),
        ("می\u200c\u200cروم", False),
        ("می\u200c\u200c\u200cروم", False),
        ("کتاب\u200c1", False),
        ("1\u200cکتاب", False),
        ("a\u200c\u0301b", False),
        ("ജനിച്ചിട്ടുള്ളവരാണ്\u200c", False),
    ],
)
def test_is_word_accepts_only_single_word_internal_zwnj(token: str, expected: bool):
    assert text_type._is_word(token) is expected


def test_exceeds_cap_ratio_handles_persian_and_ligature_split_zwnj_words():
    assert text_type.exceeds_cap_ratio("دانش‌آموزان کتاب‌هایشان می‌خوانند") is False
    assert text_type.exceeds_cap_ratio("می‌روم و کتاب‌ها را می‌خوانم") is False
    assert text_type.exceeds_cap_ratio("Auf\u200clage Bericht") is True
    assert text_type.exceeds_cap_ratio("die auf\u200clage steigt heute") is False


@pytest.mark.parametrize(
    ("text", "threshold", "expected"),
    [
        # -- repeated ZWNJs cannot inflate the alpha ratio --
        ("a" + "\u200c" * 10 + "12345", 0.5, True),
        ("a" + "\u200c" * 10 + "b", 0.5, True),
        ("a" + "\u200c" * 9 + "b", 0.5, True),
        ("\u200c" * 20, 0.5, True),
        # -- leading/trailing ZWNJ adjacent to whitespace yields 4/11 = 0.3636 < 0.4 --
        ("کتاب\u200c 123456", 0.4, True),
        ("123456 \u200cکتاب", 0.4, True),
        # -- single word-internal ZWNJs count with their word --
        ("می‌روم کتاب‌ها", 0.95, False),
    ],
)
def test_under_non_alpha_ratio_rejects_non_internal_and_repeated_zwnj(
    text: str, threshold: float, expected: bool
):
    assert text_type.under_non_alpha_ratio(text, threshold=threshold) is expected


def test_adversarial_zwnj_padding_cannot_pass_narrative_or_title_checks():
    padded = "a" + "\u200c" * 10 + "12345"
    assert text_type.is_possible_narrative_text(padded, languages=[]) is False
    assert text_type.is_possible_title(padded, languages=[]) is False


def test_is_possible_title_rejects_persian_comma_salutations():
    assert text_type.is_possible_title("دوستان عزیز من،", languages=[]) is False
    assert text_type.is_possible_title("دوستان عزیز من", languages=[]) is True


@pytest.mark.parametrize(
    "text",
    [
        "آیا دانش‌آموزان کتاب‌هایشان را می‌خوانند؟ بله، آن‌ها هر روز مطالعه می‌کنند.",
        "او پرسید: «آیا کتاب‌هایتان را آورده‌اید؟» ما گفتیم که همه آماده هستیم.",
        "یہ پہلا جملہ ہے جو کافی لمبا ہے۔ یہ دوسرا جملہ ہے جو واضح ہے۔",
    ],
)
def test_is_possible_narrative_text_for_persian_and_urdu_multi_sentence_paragraphs(text: str):
    assert text_type.sentence_count(text) == 2
    assert text_type.is_possible_narrative_text(text) is True


def test_letter_checks_use_bounded_memory_on_long_zwnj_input():
    unit = "دانش‌آموزان کتاب‌هایشان می‌خوانند؟ می‌روم\u200c\u200c 12345، "
    text = unit * (5_000_000 // len(unit.encode()))
    word = "می‌روم" * 150_000

    tracemalloc.start()
    try:
        ratio_result = text_type.under_non_alpha_ratio(text)
        word_result = text_type._is_word(word)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert ratio_result is False
    assert word_result is True
    assert peak < 100_000
