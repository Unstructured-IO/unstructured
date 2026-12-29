"""Test suite for `unstructured.partition.pdf_image.pdfminer_rtl`."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pdfminer.layout import LAParams, LTChar, LTPage

from unstructured.partition.pdf_image.pdfminer_processing import (
    get_words_from_obj,
    map_bbox_and_index,
)
from unstructured.partition.pdf_image.pdfminer_rtl import ReadingOrderFigure, ReadingOrderPage
from unstructured.partition.pdf_image.pdfminer_utils import extract_text_objects, init_pdfminer

CHAR_WIDTH = 5


def _char(text: str, x: float, y: float = 100, width: float = CHAR_WIDTH) -> LTChar:
    font = MagicMock()
    font.is_vertical.return_value = False
    font.get_descent.return_value = 0
    return LTChar(
        matrix=(1, 0, 0, 1, x, y),
        font=font,
        fontsize=10,
        scaling=1,
        rise=0,
        text=text,
        textwidth=width / 10,
        textdisp=0,
        ncs=MagicMock(),
        graphicstate=MagicMock(),
    )


def _page(*runs: tuple[int, str], y: float = 100) -> ReadingOrderPage:
    """A page with `runs`, in stream order, each drawn left to right from the given column."""
    page = ReadingOrderPage(1, (0, 0, 600, 800))
    for column, text in runs:
        page.extend(_char(c, (column + i) * CHAR_WIDTH, y) for i, c in enumerate(text))
    return page


def _lines(page: LTPage) -> list[str]:
    page.analyze(LAParams())
    return [line.get_text().rstrip("\n") for line in extract_text_objects(page)]


@pytest.mark.parametrize(
    "text",
    ["شروط العقد", "תנאי החוזה", "شروع خوب در زندگی"],
)
def test_it_reads_a_right_to_left_line_in_reading_order(text: str):
    assert _lines(_page((0, text[::-1]))) == [text]


def test_it_reads_text_that_is_already_stored_in_reading_order():
    text = "شروط العقد"
    page = ReadingOrderPage(1, (0, 0, 600, 800))
    page.extend(_char(c, 200 - i * CHAR_WIDTH) for i, c in enumerate(text))

    assert _lines(page) == [text]


def test_it_joins_the_parts_of_a_line_around_its_numbers():
    # -- the parts are stored in reading order, so each one is drawn to the left of the last --
    parts = [(13, "يبدأ في "[::-1]), (11, "15"), (4, " يناير "[::-1]), (0, "2026")]

    assert _lines(_page(*parts)) == ["يبدأ في 15 يناير 2026"]


@pytest.mark.parametrize(
    ("drawn", "expected"),
    [
        ("مهرد 1,250.50 موسرلا", "الرسوم 1,250.50 درهم"),
        ("15/01/2026 خيرات", "تاريخ 15/01/2026"),
        ("ةميق نم %5 ةبسن", "نسبة 5% من قيمة"),
        ("ריחמהמ 17% סמ", "מס 17% מהמחיר"),
        ("تافلم Microsoft Word جمانرب", "برنامج Microsoft Word ملفات"),
        ("ةفاضإ Word 2016 جمانرب", "برنامج Word 2016 إضافة"),
        ("20 10 نيب", "بين 10 20"),
    ],
)
def test_it_keeps_numbers_and_left_to_right_phrases_as_they_are(drawn: str, expected: str):
    assert _lines(_page((0, drawn))) == [expected]


def test_it_reverses_only_the_right_to_left_phrase_of_an_english_sentence():
    assert _lines(_page((0, "The word مالس means peace"))) == ["The word سلام means peace"]


@pytest.mark.parametrize(
    ("other_line", "expected"),
    [
        ("ةرازولا نم ةصخرملا تاكرشلا ةمئاق", "شركة Microsoft"),
        ("A list of the companies with a license", "Microsoft شركة"),
    ],
)
def test_the_page_decides_the_direction_of_a_line_that_could_have_either(
    other_line: str, expected: str
):
    page = _page((0, "Microsoft ةكرش"))
    page.extend(_page((0, other_line), y=300))

    assert expected in _lines(page)


@pytest.mark.parametrize("drawn", ["(PDF) تافلم", ")PDF( تافلم"])
def test_it_pairs_brackets_whether_stored_as_drawn_or_as_typed(drawn: str):
    assert _lines(_page((0, drawn))) == ["ملفات (PDF)"]


def test_it_keeps_the_bracket_of_a_list_number():
    assert _lines(_page((0, "طورشلا )1"))) == ["1) الشروط"]


@pytest.mark.parametrize("mark_first", [True, False])
def test_it_keeps_a_vowel_mark_after_its_letter(mark_first: bool):
    page = ReadingOrderPage(1, (0, 0, 600, 800))
    for column, (letter, mark) in enumerate([("د", "ٌ"), ("م", "َ")]):
        x = column * CHAR_WIDTH
        chars = [_char(letter, x), _char(mark, x + CHAR_WIDTH / 2, width=0)]
        page.extend(reversed(chars) if mark_first else chars)

    assert _lines(page) == ["مَدٌ"]


def test_it_replaces_the_shapes_of_letters_with_the_letters():
    # -- the forms of "سلام" as drawn, with one glyph for the two letters "لا" --
    assert _lines(_page((0, "\ufee1\ufefc\ufeb3"))) == ["سلام"]


def test_it_adds_a_space_where_words_are_separated_only_by_a_gap():
    assert _lines(_page((0, "دقعلا"), (6, "طورش"))) == ["شروط العقد"]


def test_it_joins_a_line_that_starts_and_ends_with_english_in_brackets():
    # -- the parts of "(PMP) و(AWS)." as Word stores them, two of them before any Arabic letter --
    parts = [(9, "PMP"), (12, "("), (3, "AWS"), (1, ".)"), (6, "("), (7, "و"), (8, ")")]
    page = _page(*parts)
    page.extend(_page((0, "ةينهملا تاداهشلا ىلع لوصحلل ةينازيم"), y=300))

    assert _lines(page)[-1] == "(PMP)و(AWS)."


def test_it_reads_an_english_sentence_on_an_arabic_page():
    page = _page((0, "The word مالس means peace."))
    page.extend(_page((0, "ةينهملا تاداهشلا ىلع لوصحلل ةينازيم"), y=300))

    assert _lines(page)[-1] == "The word سلام means peace."


def test_it_drops_a_space_drawn_over_the_full_stop():
    page = _page((0, ".دقعلا"))
    page.add(_char(" ", 0.5))

    assert _lines(page) == ["العقد."]


def test_it_keeps_the_columns_of_a_row_apart():
    page = _page((40, "ىلوألا"), (0, "ةيناثلا"))

    assert sorted(_lines(page)) == sorted(["الأولى", "الثانية"])


def test_it_does_not_reorder_rotated_text():
    text = "شروط"
    page = ReadingOrderPage(1, (0, 0, 600, 800))
    for i, c in enumerate(text):
        char = _char(c, 200 - i * CHAR_WIDTH)
        char.matrix = (-1, 0, 0, -1, char.x0, char.y0)
        page.add(char)

    assert _lines(page) == [text]


def test_it_reads_a_line_of_arabic_digits():
    assert _lines(_page((0, "٢٠٢٦"))) == ["٢٠٢٦"]


def test_it_leaves_left_to_right_text_to_pdfminer():
    # -- drawn out of order, which would be put right in a right-to-left line --
    runs = [(6, "world"), (0, "Hello")]
    pdfminer_page = LTPage(1, (0, 0, 600, 800))
    pdfminer_page.extend(_page(*runs))

    assert _lines(_page(*runs)) == _lines(pdfminer_page)


def test_pdfminer_is_set_up_to_use_it():
    device, _ = init_pdfminer()
    device.begin_page(MagicMock(mediabox=(0, 0, 600, 800)), (1, 0, 0, 1, 0, 0))
    assert isinstance(device.cur_item, ReadingOrderPage)

    device.ctm = (1, 0, 0, 1, 0, 0)
    device.begin_figure("Fm1", (10, 20, 110, 220), (1, 0, 0, 1, 0, 0))
    assert isinstance(device.cur_item, ReadingOrderFigure)
    assert device.cur_item.bbox == (10, 20, 110, 220)


def test_a_link_on_several_right_to_left_words_keeps_all_of_them():
    page = _page((0, "عيقوتلا لبق طورشلا أرقا مث"))
    page.analyze(LAParams())
    text_box = next(iter(page))
    # -- the link is on the words "اقرأ الشروط", drawn in columns 12 to 22 --
    bbox = (12 * CHAR_WIDTH, 690, 23 * CHAR_WIDTH, 700)

    _, words = get_words_from_obj(text_box, height=800)
    link = map_bbox_and_index(words, {"bbox": bbox})

    assert link["text"] == "اقرأ الشروط"
    assert text_box.get_text()[link["start_index"] :].startswith("اقرأ الشروط")
