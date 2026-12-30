# pyright: reportPrivateUsage=false

"""Unit-test suite for the `unstructured.partition.lang` module."""

from __future__ import annotations

import io
import os
import pathlib
import subprocess
import sys

import pytest

from test_unstructured.unit_utils import LogCaptureFixture, example_doc_path
from unstructured.documents.elements import (
    NarrativeText,
    PageBreak,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.auto import partition
from unstructured.partition.common.lang import (
    _clean_ocr_languages_arg,
    _convert_language_code_to_pytesseract_lang_code,
    apply_lang_metadata,
    check_language_args,
    detect_languages,
    prepare_languages_for_tesseract,
    tesseract_to_paddle_language,
)

DIRECTORY = pathlib.Path(__file__).parent.resolve()
EXAMPLE_DOCS_DIRECTORY = os.path.join(DIRECTORY, "..", "..", "example-docs")


def test_prepare_languages_for_tesseract_with_one_language():
    languages = ["en"]
    assert prepare_languages_for_tesseract(languages) == "eng"


def test_prepare_languages_for_tesseract_with_duplicated_languages():
    languages = ["en", "eng"]
    assert prepare_languages_for_tesseract(languages) == "eng"


def test_prepare_languages_for_tesseract_special_case():
    languages = ["osd"]
    assert prepare_languages_for_tesseract(languages) == "osd"

    languages = ["equ"]
    assert prepare_languages_for_tesseract(languages) == "equ"


def test_prepare_languages_for_tesseract_removes_empty_inputs():
    languages = ["kbd", "es"]
    assert prepare_languages_for_tesseract(languages) == "spa+spa_old"


def test_prepare_languages_for_tesseract_includes_variants():
    languages = ["chi"]
    assert prepare_languages_for_tesseract(languages) == "chi_sim+chi_sim_vert+chi_tra+chi_tra_vert"


def test_prepare_languages_for_tesseract_with_multiple_languages():
    languages = ["ja", "afr", "en", "equ"]
    assert prepare_languages_for_tesseract(languages) == "jpn+jpn_vert+afr+eng+equ"


def test_prepare_languages_for_tesseract_warns_nonstandard_language(caplog: LogCaptureFixture):
    languages = ["zzz", "chi"]
    assert prepare_languages_for_tesseract(languages) == "chi_sim+chi_sim_vert+chi_tra+chi_tra_vert"
    assert "not a valid standard language code" in caplog.text


def test_prepare_languages_for_tesseract_warns_non_tesseract_language(caplog: LogCaptureFixture):
    languages = ["kbd", "eng"]
    assert prepare_languages_for_tesseract(languages) == "eng"
    assert "not a language supported by Tesseract" in caplog.text


def test_prepare_languages_for_tesseract_None_languages():
    with pytest.raises(ValueError, match="`languages` can not be `None`"):
        languages = None
        prepare_languages_for_tesseract(languages)


def test_prepare_languages_for_tesseract_no_valid_languages(caplog: LogCaptureFixture):
    languages = [""]
    assert prepare_languages_for_tesseract(languages) == "eng"
    assert "Failed to find any valid standard language code from languages" in caplog.text


@pytest.mark.parametrize(
    ("tesseract_lang", "expected_lang"),
    [
        ("eng", "en"),
        ("chi_sim", "ch"),
        ("chi_tra", "chinese_cht"),
        ("deu", "german"),
        ("jpn", "japan"),
        ("kor", "korean"),
    ],
)
def test_tesseract_to_paddle_language_valid_codes(tesseract_lang: str, expected_lang: str):
    assert expected_lang == tesseract_to_paddle_language(tesseract_lang)


def test_tesseract_to_paddle_language_invalid_codes(caplog: LogCaptureFixture):
    tesseract_lang = "unsupported_lang"
    assert tesseract_to_paddle_language(tesseract_lang) == "en"
    assert "unsupported_lang is not a language code supported by PaddleOCR," in caplog.text


@pytest.mark.parametrize(
    ("tesseract_lang", "expected_lang"),
    [
        ("ENG", "en"),
        ("Fra", "fr"),
        ("DEU", "german"),
    ],
)
def test_tesseract_to_paddle_language_case_sensitivity(tesseract_lang: str, expected_lang: str):
    assert expected_lang == tesseract_to_paddle_language(tesseract_lang)


def test_detect_languages_english_auto():
    text = "This is a short sentence."
    assert detect_languages(text) == ["eng"]


def test_detect_languages_english_provided():
    text = "This is another short sentence."
    languages = ["en"]
    assert detect_languages(text, languages) == ["eng"]


def test_detect_languages_korean_auto():
    text = "안녕하세요"
    assert detect_languages(text) == ["kor"]


def test_detect_languages_gets_multiple_languages():
    text = "My lubimy mleko i chleb."
    assert detect_languages(text) == ["ces", "pol", "slk"]


@pytest.mark.parametrize(
    ("text", "languages", "expected"),
    [
        ("Bonjour le monde", ["fra"], ["fra"]),
        ("Hallo Welt", ["de"], ["deu"]),
        ("Hi there.", ["spa", "eng"], ["spa", "eng"]),
    ],
)
def test_detect_languages_short_ascii_text_keeps_provided_languages(
    text: str, languages: list[str], expected: list[str]
):
    assert detect_languages(text, languages) == expected


def test_detect_languages_short_ascii_text_ignores_fallback_when_languages_provided():
    result = detect_languages("Hi there.", ["fra"], language_fallback=lambda t: None)
    assert result == ["fra"]


def test_detect_languages_does_not_call_fallback_when_languages_provided():
    def fallback(text: str) -> list[str]:
        raise AssertionError("language_fallback must not be called for explicit languages")

    assert detect_languages("Hi there.", ["fra"], language_fallback=fallback) == ["fra"]


def test_detect_languages_warns_for_auto_and_other_input(caplog: LogCaptureFixture):
    text = "This is another short sentence."
    languages = ["en", "auto", "rus"]
    assert detect_languages(text, languages) == ["eng"]
    assert "rest of the inputted languages will be ignored" in caplog.text


def test_detect_languages_raises_TypeError_for_invalid_languages():
    with pytest.raises(TypeError):
        text = "This is a short sentence."
        detect_languages(text, languages="eng") == ["eng"]  # type: ignore


def test_apply_lang_metadata_has_no_warning_for_PageBreak(caplog: LogCaptureFixture):
    elements = [NarrativeText("Sample text."), PageBreak("")]
    elements = list(
        apply_lang_metadata(
            elements=elements,
            languages=["auto"],
            detect_language_per_element=True,
        ),
    )
    assert "No features in text." not in [rec.message for rec in caplog.records]


@pytest.mark.parametrize(
    ("lang_in", "expected_lang"),
    [
        ("en", "eng"),
        ("fr", "fra"),
    ],
)
def test_convert_language_code_to_pytesseract_lang_code(lang_in: str, expected_lang: str):
    assert expected_lang == _convert_language_code_to_pytesseract_lang_code(lang_in)


@pytest.mark.parametrize(
    ("input_ocr_langs", "expected"),
    [
        (["eng"], "eng"),  # list
        ('"deu"', "deu"),  # extra quotation marks
        ("[deu]", "deu"),  # brackets
        ("['deu']", "deu"),  # brackets and quotation marks
        (["[deu]"], "deu"),  # list, brackets and quotation marks
        (['"deu"'], "deu"),  # list and quotation marks
        ("deu+spa", "deu+spa"),  # correct input
    ],
)
def test_clean_ocr_languages_arg(input_ocr_langs: str, expected: str):
    assert _clean_ocr_languages_arg(input_ocr_langs) == expected


def test_detect_languages_handles_spelled_out_languages():
    languages = detect_languages(text="Sample text longer than 5 words.", languages=["Spanish"])
    assert languages == ["spa"]


@pytest.mark.parametrize(
    ("languages", "expected"),
    [
        (["Turkmen"], ["tuk"]),
        (["turkmen"], ["tuk"]),
        (["Samoan"], ["smo"]),
        (["Igbo"], ["ibo"]),
        (["Chichewa"], ["nya"]),
        (["Greenlandic"], ["kal"]),
        (["Norwegian Nynorsk"], ["nno"]),
        (["Catalan"], ["cat"]),
        (["Valencian"], ["cat"]),
        (["catalan; Valencian"], ["cat"]),
    ],
)
def test_detect_languages_matches_full_iso639_names_without_prefix_truncation(
    languages: list[str], expected: list[str]
):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, languages) == expected


@pytest.mark.parametrize("invalid_lang", ["unknown", "default", "testing", "snum", "ge"])
def test_detect_languages_rejects_invalid_names_with_code_prefixes(
    invalid_lang: str, caplog: LogCaptureFixture
):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, [invalid_lang]) == []
    assert "not a valid standard language code" in caplog.text


def test_detect_languages_fallback_does_not_truncate_language_names():
    assert detect_languages("Hi there.", language_fallback=lambda _: ["unknown"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["unknown (Brazil)"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["not (a language)"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["Turkmen"]) == ["tuk"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["Swahili"]) == ["swa"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["Portuguese (Brazil)"]) == [
        "por"
    ]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["eng (US)"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["por (Brazil)"]) == ["por"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["English-US"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["English_US"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["English US"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["English\tUS"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["English\u00a0US"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["Chinese Simplified"]) == [
        "zho"
    ]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["unknown US"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["unknown\tUS"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["not a language"]) is None
    assert (
        detect_languages("Hi there.", language_fallback=lambda _: ["not\u00a0a\u00a0language"])
        is None
    )
    assert detect_languages("Hi there.", language_fallback=lambda _: ["unknown-US"]) is None
    assert detect_languages("Hi there.", language_fallback=lambda _: ["en-US"]) == ["eng"]
    assert detect_languages("Hi there.", language_fallback=lambda _: ["pt_BR"]) == ["por"]


@pytest.mark.parametrize(
    ("languages", "expected"),
    [
        (["Portuguese (Brazil)"], ["por"]),
        (["portuguese (brazil)"], ["por"]),
        (["eng (US)"], ["eng"]),
        (["por (Brazil)"], ["por"]),
        (["en (US)"], ["eng"]),
        (["pt (BR)"], ["por"]),
        (["English (United States)"], ["eng"]),
        (["English-US"], ["eng"]),
        (["English_US"], ["eng"]),
        (["English US"], ["eng"]),
        (["English\tUS"], ["eng"]),
        (["English\u00a0US"], ["eng"]),
        (["English.US"], ["eng"]),
        (["English–US"], ["eng"]),
        (["Chinese Simplified"], ["zho"]),
        (["Chinese Traditional"], ["zho"]),
        (["Portuguese/Brazil"], ["por"]),
        (["Norwegian Nynorsk (Norway)"], ["nno"]),
        (["Portuguese-BR"], ["por"]),
        (["Chinese_Simplified"], ["zho"]),
        (["Swahili-KE"], ["swa"]),
        (["Spanish (Mexico)"], ["spa"]),
        (["Chinese (Simplified)"], ["zho"]),
        (["Swahili (Kenya)"], ["swa"]),
        (["Portuguese - Brazil"], ["por"]),
        (["Greek, Ancient (to 1453)"], ["grc"]),
        (["Tonga (Nyasa)"], ["tog"]),
    ],
)
def test_detect_languages_matches_regional_language_names(
    languages: list[str], expected: list[str], caplog: LogCaptureFixture
):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, languages) == expected
    assert "not a valid standard language code" not in caplog.text


@pytest.mark.parametrize(
    "invalid_lang",
    [
        "unknown (Brazil)",
        "not (a language)",
        "not a language",
        "not\ta\tlanguage",
        "not\u00a0a\u00a0language",
        "unknown-foo (bar)",
        "unknown US",
        "unknown\tUS",
        "unknown\u00a0US",
        "ge (test)",
        "unknown-US",
        "default_en",
        "testing-123",
        "snum_1",
        "ge-US",
        "English-",
        "English ()",
    ],
)
def test_detect_languages_rejects_invalid_qualified_names(
    invalid_lang: str, caplog: LogCaptureFixture
):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, [invalid_lang]) == []
    assert "not a valid standard language code" in caplog.text


def test_apply_lang_metadata_regional_names_explicit_and_fallback():
    for lang_input, expected in (
        ("Portuguese (Brazil)", "por"),
        ("eng (US)", "eng"),
        ("por (Brazil)", "por"),
        ("English-US", "eng"),
        ("English_US", "eng"),
        ("English US", "eng"),
        ("English\tUS", "eng"),
        ("English\u00a0US", "eng"),
        ("Chinese Simplified", "zho"),
    ):
        explicit = list(
            apply_lang_metadata(
                elements=[NarrativeText("First sentence."), NarrativeText("Second sentence.")],
                languages=[lang_input],
            )
        )
        assert [e.metadata.languages for e in explicit] == [[expected], [expected]]

        fallback = list(
            apply_lang_metadata(
                elements=[NarrativeText("Hi.")],
                languages=["auto"],
                language_fallback=lambda _, value=lang_input: [value],
            )
        )
        assert [e.metadata.languages for e in fallback] == [[expected]]


def test_long_invalid_language_values_are_rejected_promptly():
    import time

    long_invalid = "a" + " " * 100_000 + "b"
    text = "This text is long enough to skip the rule for short text."
    elements = [NarrativeText(f"Paragraph {i} with enough words.") for i in range(10)]

    start = time.monotonic()
    assert detect_languages(text, [long_invalid]) == []
    assert detect_languages("Hi there.", language_fallback=lambda _: [long_invalid]) is None
    assert prepare_languages_for_tesseract([long_invalid]) == "eng"
    result = list(
        apply_lang_metadata(
            elements=elements,
            languages=[long_invalid],
            detect_language_per_element=True,
        )
    )
    elapsed = time.monotonic() - start

    assert [e.metadata.languages for e in result] == [[] for _ in elements]
    assert elapsed < 1.0


def test_apply_lang_metadata_fallback_maps_tesseract_language_names_and_locales():
    elements = [NarrativeText("Hi.")]
    swahili = list(
        apply_lang_metadata(
            elements=elements,
            languages=["auto"],
            language_fallback=lambda _: ["Swahili"],
        )
    )
    assert [e.metadata.languages for e in swahili] == [["swa"]]

    locale = list(
        apply_lang_metadata(
            elements=[NarrativeText("Hi.")],
            languages=["auto"],
            language_fallback=lambda _: ["en-US"],
        )
    )
    assert [e.metadata.languages for e in locale] == [["eng"]]


@pytest.mark.parametrize(
    ("languages", "expected"),
    [
        (["eng "], ["eng"]),
        ([" eng "], ["eng"]),
        ([" en-US "], ["eng"]),
        ([" Spanish "], ["spa"]),
        (["Swahili "], ["swa"]),
        (["chi_sim "], ["zho"]),
    ],
)
def test_detect_languages_strips_whitespace_on_explicit_values(
    languages: list[str], expected: list[str]
):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, languages) == expected


def test_apply_lang_metadata_strips_whitespace_on_explicit_code():
    elements = [NarrativeText("First sentence."), NarrativeText("Second sentence.")]
    result = list(apply_lang_metadata(elements=elements, languages=["eng "]))
    assert [e.metadata.languages for e in result] == [["eng"], ["eng"]]


def test_apply_lang_metadata_resolves_explicit_multiple_languages_once(
    monkeypatch: pytest.MonkeyPatch,
):
    from unstructured.partition.common import lang

    calls = 0
    original_detect = lang.detect_languages

    def counting_detect(text: str, **kwargs):
        nonlocal calls
        calls += 1
        return original_detect(text, **kwargs)

    monkeypatch.setattr(lang, "detect_languages", counting_detect)
    elements = [NarrativeText("First sentence."), NarrativeText("Second sentence."), PageBreak("")]

    result = list(apply_lang_metadata(elements=elements, languages=["eng ", "fra "]))

    assert [e.metadata.languages for e in result] == [["eng", "fra"], ["eng", "fra"], None]
    assert result[0].metadata.languages is not result[1].metadata.languages
    assert calls == 1


def test_apply_lang_metadata_resolves_invalid_explicit_languages_once(
    caplog: LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    from unstructured.partition.common import lang

    calls = 0
    original_detect = lang.detect_languages

    def counting_detect(text: str, **kwargs):
        nonlocal calls
        calls += 1
        return original_detect(text, **kwargs)

    monkeypatch.setattr(lang, "detect_languages", counting_detect)
    elements = [NarrativeText("First sentence."), NarrativeText("Second sentence."), PageBreak("")]

    result = list(apply_lang_metadata(elements=elements, languages=["unknown"]))

    assert [e.metadata.languages for e in result] == [[], [], None]
    assert result[0].metadata.languages is not result[1].metadata.languages
    assert calls == 1
    warnings = [
        r for r in caplog.records if "unknown is not a valid standard language code" in r.message
    ]
    assert len(warnings) == 1


def test_prepare_languages_for_tesseract_handles_iso639_language_names():
    assert prepare_languages_for_tesseract(["Catalan"]) == "cat"
    assert prepare_languages_for_tesseract(["eng "]) == "eng"
    assert prepare_languages_for_tesseract(["Portuguese (Brazil)"]) == "por"


@pytest.mark.parametrize(
    ("languages", "expected"),
    [
        (["en-US"], ["eng"]),
        (["es_MX"], ["spa"]),
        (["zh-CN"], ["zho"]),
        (["zh-Hans-CN"], ["zho"]),
        (["EN-gb", "fr-CA"], ["eng", "fra"]),
        (["en-US", "en-GB", "es", "en"], ["eng", "spa"]),
        # -- a Tesseract code with a suffix keeps working --
        (["chi_sim"], ["zho"]),
    ],
)
def test_detect_languages_reads_locale_tags(languages: list[str], expected: list[str]):
    text = "This text is long enough to skip the rule for short text."
    assert detect_languages(text, languages) == expected


@pytest.mark.parametrize(
    ("locale_tag", "language", "expected"),
    [
        ("en-US", "en", "eng"),
        ("pt_BR", "pt", "por"),
        ("de-AT", "de", "deu"),
        ("es-MX", "es", "spa+spa_old"),
        ("zh-CN", "zh", "chi_sim+chi_sim_vert+chi_tra+chi_tra_vert"),
        # -- a three-letter code can be a Tesseract code itself --
        ("jpn-JP", "jpn", "jpn"),
        ("spa_MX", "spa", "spa"),
    ],
)
def test_prepare_languages_for_tesseract_reads_locale_tags(
    locale_tag: str, language: str, expected: str
):
    assert prepare_languages_for_tesseract([language]) == expected
    assert prepare_languages_for_tesseract([locale_tag]) == expected


def test_detect_languages_short_text_fallback_returns_none():
    """Short ASCII text with language_fallback returning None leaves language unspecified."""
    result = detect_languages(
        text="Hi there.",
        language_fallback=lambda t: None,
    )
    assert result is None


def test_detect_languages_short_text_fallback_returns_custom():
    """Short ASCII text triggers fallback; we assert the fallback's return is used as-is."""
    # Any short (<5 word) ASCII text would hit the fallback; content is irrelevant.
    result = detect_languages(
        text="Hi there.",
        language_fallback=lambda t: ["fra"],
    )
    assert result == ["fra"]


def test_detect_languages_short_text_default_eng_without_fallback():
    """Short ASCII text without fallback still defaults to English (backward compat)."""
    result = detect_languages(text="Hi there.")
    assert result == ["eng"]


def test_apply_lang_metadata_keeps_provided_languages_on_short_elements():
    elements = [
        NarrativeText("Le rapport annuel de la société est maintenant disponible pour tous."),
        NarrativeText("Merci beaucoup"),
    ]
    result = list(
        apply_lang_metadata(
            elements=elements,
            languages=["fra"],
            detect_language_per_element=True,
        ),
    )
    assert [e.metadata.languages for e in result] == [["fra"], ["fra"]]


def test_apply_lang_metadata_with_language_fallback():
    """apply_lang_metadata passes language_fallback so short text can return None."""
    elements = [NarrativeText("Hi.")]
    result = list(
        apply_lang_metadata(
            elements=elements,
            languages=["auto"],
            language_fallback=lambda t: None,
        )
    )
    assert len(result) == 1
    assert result[0].metadata.languages is None


@pytest.mark.parametrize(
    ("languages", "ocr_languages", "expected_langs"),
    [
        (["spa"], "deu", ["spa"]),
        (["spanish"], "english", ["spa"]),
        (["spa"], "[deu]", ["spa"]),
        (["spa"], '"deu"', ["spa"]),
        (["spa"], ["deu"], ["spa"]),
        (["spa"], ["[deu]"], ["spa"]),
        (["spa+deu"], "eng+deu", ["spa", "deu"]),
    ],
)
def test_check_language_args_uses_languages_when_ocr_languages_and_languages_are_both_defined(
    languages: list[str],
    ocr_languages: list[str] | str,
    expected_langs: list[str],
    caplog: LogCaptureFixture,
):
    returned_langs = check_language_args(
        languages=languages,
        ocr_languages=ocr_languages,
    )
    for lang in returned_langs:  # type: ignore
        assert lang in expected_langs
        assert "ocr_languages" in caplog.text


@pytest.mark.parametrize(
    ("languages", "ocr_languages", "expected_langs"),
    [
        # raise warning and use `ocr_languages` when `languages` is empty or None
        ([], "deu", ["deu"]),
        ([""], '"deu"', ["deu"]),
        ([""], "deu", ["deu"]),
        ([""], "[deu]", ["deu"]),
    ],
)
def test_check_language_args_uses_ocr_languages_when_languages_is_empty_or_None(
    languages: list[str],
    ocr_languages: str,
    expected_langs: list[str],
    caplog: LogCaptureFixture,
):
    returned_langs = check_language_args(languages=languages, ocr_languages=ocr_languages)
    for lang in returned_langs:  # type: ignore
        assert lang in expected_langs
        assert "ocr_languages" in caplog.text


@pytest.mark.parametrize(
    ("languages", "ocr_languages"),
    [
        ([], None),  # how check_language_args is called from auto.partition()
        ([""], None),
    ],
)
def test_check_language_args_returns_None(
    languages: list[str],
    ocr_languages: None,
):
    returned_langs = check_language_args(languages=languages, ocr_languages=ocr_languages)
    assert returned_langs is None


def test_partition_does_not_detect_languages_when_languages_is_an_empty_string():
    text = "This is a plain English sentence that is long enough to be detected."

    elements = partition(file=io.BytesIO(text.encode()), content_type="text/plain", languages=[""])

    assert [e.text for e in elements] == [text]
    assert all(e.metadata.languages is None for e in elements)


def test_partition_uses_ocr_languages_when_languages_is_an_empty_string():
    text = "This is a plain English sentence that is long enough to be detected."

    elements = partition(
        file=io.BytesIO(text.encode()),
        content_type="text/plain",
        languages=[""],
        ocr_languages="deu",
    )

    assert [e.metadata.languages for e in elements] == [["deu"]]


@pytest.mark.parametrize("content_type", ["application/pdf", "image/png"])
def test_partition_still_gives_pdfs_and_images_the_default_ocr_language(
    content_type: str, monkeypatch: pytest.MonkeyPatch
):
    received: list[object] = []

    def fake_partitioner(**kwargs: object) -> list[object]:
        received.append(kwargs["languages"])
        return []

    monkeypatch.setattr(
        "unstructured.partition.auto._PartitionerLoader.get", lambda *_: fake_partitioner
    )
    monkeypatch.setattr(
        "unstructured.partition.auto.detect_filetype",
        lambda **_: FileType.from_mime_type(content_type),
    )

    partition(file=io.BytesIO(b"x"), content_type=content_type, languages=[""])

    assert received == [None]


def test_check_language_args_returns_auto():
    assert check_language_args(languages=["eng", "spa", "auto"], ocr_languages=None) == ["auto"]


@pytest.mark.parametrize(
    ("languages", "ocr_languages"),
    [
        ([], ["auto"]),
        ([""], "eng+auto"),
    ],
)
def test_check_language_args_raises_error_when_ocr_languages_contains_auto(
    languages: list[str],
    ocr_languages: str | list[str],
):
    with pytest.raises(ValueError):
        check_language_args(
            languages=languages,
            ocr_languages=ocr_languages,
        )


@pytest.mark.parametrize(
    "filename",
    [
        "language-docs/UDHR_first_article_all.txt",
        "language-docs/eng_spa_mult.txt",
        "book-war-and-peace-1p.txt",
    ],
)
def test_detect_languages_same_with_langdetect_and_langdetect_rs(
    filename: str, monkeypatch: pytest.MonkeyPatch
):
    langdetect = pytest.importorskip("langdetect")
    langdetect_rs = pytest.importorskip("langdetect_rs")
    with open(example_doc_path(filename), encoding="utf-8") as f:
        paragraphs = [p for p in f.read().split("\n\n") if p.strip()]

    def detect_all(module) -> list[list[tuple[str, float]]]:
        monkeypatch.setattr(module.DetectorFactory, "seed", 0)
        results = []
        for paragraph in paragraphs:
            try:
                results.append([(x.lang, x.prob) for x in module.detect_langs(paragraph)])
            except module.LangDetectException:
                results.append([])
        return results

    assert detect_all(langdetect_rs) == detect_all(langdetect)


def _run_lang_import(
    script: str, use_langdetect_rs: str | None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DO_NOT_TRACK": "1"}
    env.pop("UNSTRUCTURED_USE_LANGDETECT_RS", None)
    if use_langdetect_rs is not None:
        env["UNSTRUCTURED_USE_LANGDETECT_RS"] = use_langdetect_rs
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return result


def test_lang_uses_langdetect_by_default():
    _run_lang_import(
        """
import langdetect
from unstructured.partition.common import lang
assert lang.detect_langs is langdetect.detect_langs
""",
        use_langdetect_rs=None,
    )


def test_lang_uses_langdetect_rs_when_enabled():
    pytest.importorskip("langdetect_rs")
    _run_lang_import(
        """
import langdetect_rs
from unstructured.partition.common import lang
assert lang.detect_langs is langdetect_rs.detect_langs
assert lang.detect_languages("This is an English sentence about a cat.") == ["eng"]
""",
        use_langdetect_rs="1",
    )


def test_lang_falls_back_to_langdetect_when_langdetect_rs_is_missing():
    result = _run_lang_import(
        """
import sys
sys.modules["langdetect_rs"] = None
import langdetect
from unstructured.partition.common import lang
assert lang.detect_langs is langdetect.detect_langs
""",
        use_langdetect_rs="1",
    )
    assert "langdetect-rs is not installed" in result.stderr
