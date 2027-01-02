# pyright: reportPrivateUsage=false

from __future__ import annotations

import functools
import json
import re
import uuid
from typing import Optional, Type

import pytest
from pytest_mock import MockerFixture

from test_unstructured.unit_utils import assert_round_trips_through_JSON, example_doc_path
from unstructured.chunking.title import chunk_by_title
from unstructured.cleaners.core import group_broken_paragraphs
from unstructured.documents.elements import (
    Address,
    EmailAddress,
    ListItem,
    NarrativeText,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.text import element_from_text, partition_text
from unstructured.partition.utils.constants import UNSTRUCTURED_INCLUDE_DEBUG_METADATA

EXPECTED_OUTPUT = [
    NarrativeText(text="This is a test document to use for unit tests."),
    Address(text="Doylestown, PA 18901"),
    Title(text="Important points:"),
    ListItem(text="Hamburgers are delicious"),
    ListItem(text="Dogs are the best"),
    ListItem(text="I love fuzzy blankets"),
]

MIN_MAX_TEXT = """This is a story. This is a story that doesn't matter
 because it is just being used as an example. Hi. Hello. Howdy. Hola.
 The example is simple and repetitive and long and somewhat boring,
 but it serves a purpose. End.""".replace(
    "\n",
    "",
)

SHORT_PARAGRAPHS = """This is a story.

This is a story that doesn't matter because it is just being used as an example.

Hi.

Hello.

Howdy.

Hola.

The example is simple and repetitive and long and somewhat boring, but it serves a purpose.

End.
"""


def test_element_from_numeric_text_skips_nlp(mocker: MockerFixture):
    narrative = mocker.patch(
        "unstructured.partition.text.is_possible_narrative_text",
        side_effect=AssertionError("numeric text should not reach narrative NLP rules"),
    )
    title = mocker.patch(
        "unstructured.partition.text.is_possible_title",
        side_effect=AssertionError("numeric text should not reach title NLP rules"),
    )

    assert element_from_text("123456") == Text("123456")
    narrative.assert_not_called()
    title.assert_not_called()


@pytest.mark.parametrize(
    ("filename", "encoding"),
    [
        ("fake-text.txt", "utf-8"),
        ("fake-text.txt", None),
        ("fake-text-utf-16-be.txt", "utf-16-be"),
    ],
)
def test_partition_text_from_filename(filename: str, encoding: Optional[str]):
    elements = partition_text(example_doc_path(filename), encoding=encoding)

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename == filename
    if UNSTRUCTURED_INCLUDE_DEBUG_METADATA:
        assert {element.metadata.detection_origin for element in elements} == {"text"}


def test_partition_text_from_filename_with_metadata_filename():
    elements = partition_text(
        example_doc_path("fake-text.txt"), encoding="utf-8", metadata_filename="test"
    )

    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename == "test"


@pytest.mark.parametrize(
    "filename",
    ["fake-text-utf-16.txt", "fake-text-utf-16-le.txt", "fake-text-utf-32.txt"],
)
def test_partition_text_from_filename_default_encoding(filename: str):
    elements = partition_text(example_doc_path(filename))

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename == filename


@pytest.mark.parametrize(
    ("filename", "encoding", "error"),
    [
        ("fake-text.txt", "utf-16", UnicodeDecodeError),
        ("fake-text-utf-16-be.txt", "utf-16", UnicodeError),
    ],
)
def test_partition_text_from_filename_raises_econding_error(
    filename: str,
    encoding: Optional[str],
    error: Type[BaseException],
):
    with pytest.raises(error):
        filename = example_doc_path(filename)
        partition_text(filename=filename, encoding=encoding)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Shopping list:\n• milk\n• bread\n",
            [Title("Shopping list:"), ListItem("milk"), ListItem("bread")],
        ),
        (
            "Fruits:\n  \u25cf apple\n  \u25cf pear\nVegetables:\n  \u25cf carrot\n",
            [
                Title("Fruits:"),
                ListItem("apple"),
                ListItem("pear"),
                Title("Vegetables:"),
                ListItem("carrot"),
            ],
        ),
        (
            "We need a few things for the weekend.\nShopping list:\n• milk\n• bread\n",
            [
                NarrativeText("We need a few things for the weekend. Shopping list:"),
                ListItem("milk"),
                ListItem("bread"),
            ],
        ),
        (
            "Allowed temperature offsets for this process:\n• - 5 \u00b0C\n• 0 \u00b0C\n",
            [
                NarrativeText("Allowed temperature offsets for this process:"),
                ListItem("- 5 \u00b0C"),
                ListItem("0 \u00b0C"),
            ],
        ),
        # -- a paragraph whose structure is ambiguous is grouped as before --
        (
            "Allowed temperature offsets for this process:\r\n•- 5 \u00b0C\r\n• 0 \u00b0C\r\n",
            [
                NarrativeText(
                    "Allowed temperature offsets for this process: •- 5 \u00b0C • 0 \u00b0C"
                )
            ],
        ),
        (
            "Requirements:\n• Tighten the bolt to 10 N\u00b7m of torque\n",
            [NarrativeText("Requirements: • Tighten the bolt to 10 N\u00b7m of torque")],
        ),
        (
            "Requirements:\r\n• This installation must always be *really* safe\r\n",
            [NarrativeText("Requirements: • This installation must always be *really* safe")],
        ),
        (
            "Fruits:\n• apple\nVegetables:\n• carrots, about 2 \u00b7 3 kg of them from the"
            " farm market\n",
            [
                NarrativeText(
                    "Fruits: • apple Vegetables: • carrots, about 2 \u00b7 3 kg of them from"
                    " the farm market"
                )
            ],
        ),
        (
            "Observations:\n• Ice formed on the lake\nThe temperature dropped overnight.\n",
            [
                NarrativeText(
                    "Observations: • Ice formed on the lake The temperature dropped overnight."
                )
            ],
        ),
    ],
)
def test_partition_text_reads_a_bulleted_list_that_follows_its_lead_in_line(
    text: str, expected: list
):
    assert partition_text(text=text) == expected


def test_partition_text_reads_the_items_of_a_numbered_list():
    text = (
        "Please do these things today:\n\n"
        "1. Send the signed contract back to the client,\n"
        "   and keep a copy of it\n"
        "2. Red • blue\n"
        "3. Book the meeting room for next Tuesday morning\n\n"
        "Thank you for your help with this.\n"
    )

    assert partition_text(text=text) == [
        NarrativeText("Please do these things today:"),
        ListItem("1. Send the signed contract back to the client, and keep a copy of it"),
        ListItem("2. Red • blue"),
        ListItem("3. Book the meeting room for next Tuesday morning"),
        NarrativeText("Thank you for your help with this."),
    ]


def test_partition_text_treats_a_lone_carriage_return_as_a_line_break(tmp_path):
    """A CR-only file splits like LF. LF, CRLF, and a CR inside LF text do not change."""
    lf_paragraphs = "Hello world.\n\nSecond paragraph.\n"
    lf_lines = "one\ntwo\nthree\n"
    crlf_paragraphs = "Hello world.\r\n\r\nSecond paragraph.\r\n"
    wrapped = (
        "The big brown fox\nwas walking down the lane.\n\nAt the end of the lane,\n"
        "the fox met a bear."
    )

    lone_cr = partition_text(text="Hello world.\r\rSecond paragraph.\r")
    assert lone_cr == partition_text(text=lf_paragraphs)
    assert all("\r" not in element.text for element in lone_cr)
    assert partition_text(text="one\rtwo\rthree\r") == partition_text(text=lf_lines)
    assert partition_text(text=wrapped.replace("\n", "\r")) == partition_text(text=wrapped)
    assert partition_text(text=crlf_paragraphs) == partition_text(text=lf_paragraphs)
    assert [
        element.text for element in partition_text(text="Hello\rworld.\n\nSecond paragraph.\n")
    ] == [
        "Hello\rworld.",
        "Second paragraph.",
    ]
    assert [
        element.text
        for element in partition_text(text="Keep\rthis\n\nNext", paragraph_grouper=False)
    ] == ["Keep\rthis", "Next"]

    path = tmp_path / "classic-mac.txt"
    path.write_bytes(b"Hello world.\r\rSecond paragraph.\r")
    from_file = partition_text(filename=str(path))
    assert [(type(element), element.text) for element in from_file] == [
        (type(element), element.text) for element in lone_cr
    ]


def test_partition_text_keeps_a_carriage_return_outside_a_custom_line_split():
    """line_split decides which characters break. A CR outside that set stays in the text."""
    line_split = re.compile(r"\s*[\n\f]\s*")

    elements = partition_text(
        text="Items:\n• first\rkept\f• second\n",
        paragraph_grouper=functools.partial(group_broken_paragraphs, line_split=line_split),
    )

    assert [(type(element), element.text) for element in elements] == [
        (Title, "Items:"),
        (ListItem, "first\rkept"),
        (ListItem, "second"),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Items:\n• first\f• second\n",
            [Title("Items:"), ListItem("first"), ListItem("second")],
        ),
        (
            "Items:\n• first\fNotes after the list\n",
            [Title("Items:"), ListItem("first"), Title("Notes after the list")],
        ),
    ],
)
def test_partition_text_keeps_the_line_split_of_a_configured_paragraph_grouper(
    text: str, expected: list
):
    line_split = re.compile(r"\s*[\n\f]\s*")

    elements = partition_text(
        text=text,
        paragraph_grouper=functools.partial(group_broken_paragraphs, line_split=line_split),
    )

    assert elements == expected


def test_partition_text_from_file():
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f)

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


def test_partition_text_from_file_with_metadata_filename():
    filename = example_doc_path("fake-text.txt")
    with open(filename, "rb") as f:
        elements = partition_text(file=f, metadata_filename="test")
    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename == "test"


@pytest.mark.parametrize(
    "filename",
    ["fake-text-utf-16.txt", "fake-text-utf-16-le.txt", "fake-text-utf-32.txt"],
)
def test_partition_text_from_file_default_encoding(filename: str):
    with open(example_doc_path(filename), "rb") as f:
        elements = partition_text(file=f)
    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


def test_partition_text_from_bytes_file():
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f)

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


@pytest.mark.parametrize(
    "filename",
    ["fake-text-utf-16.txt", "fake-text-utf-16-le.txt", "fake-text-utf-32.txt"],
)
def test_partition_text_from_bytes_file_default_encoding(filename: str):
    with open(example_doc_path(filename), "rb") as f:
        elements = partition_text(file=f)

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


def test_text_partition_element_metadata_user_provided_languages():
    elements = partition_text(
        example_doc_path("book-war-and-peace-1p.txt"), strategy="fast", languages=["en"]
    )
    assert elements[0].metadata.languages == ["eng"]


def test_partition_text_from_text():
    with open(example_doc_path("fake-text.txt")) as f:
        text = f.read()

    elements = partition_text(text=text)

    assert len(elements) > 0
    assert elements == EXPECTED_OUTPUT
    for element in elements:
        assert element.metadata.filename is None


def test_partition_text_from_text_works_with_empty_string():
    assert partition_text(text="") == []


def test_partition_text_raises_with_none_specified():
    with pytest.raises(ValueError):
        partition_text()


def test_partition_text_raises_with_too_many_specified():
    filename = example_doc_path("fake-text.txt")
    with open(filename) as f:
        text = f.read()

    with pytest.raises(ValueError):
        partition_text(filename=filename, text=text)


def test_partition_text_captures_everything_even_with_linebreaks():
    text = """
    VERY IMPORTANT MEMO
    DOYLESTOWN, PA 18901
    """
    elements = partition_text(text=text)
    assert elements == [
        Title(text="VERY IMPORTANT MEMO"),
        Address(text="DOYLESTOWN, PA 18901"),
    ]
    for element in elements:
        assert element.metadata.filename is None


def test_partition_text_recognizes_addresses_in_the_first_and_last_listed_states():
    text = "Birmingham, AL 35203\n\nCheyenne, Wyoming 82001"

    elements = partition_text(text=text)

    assert elements == [
        Address(text="Birmingham, AL 35203"),
        Address(text="Cheyenne, Wyoming 82001"),
    ]


def test_partition_text_does_not_make_an_address_of_a_sentence_that_starts_with_one():
    text = "Doylestown, PA 18901 is where the team met last spring."

    elements = partition_text(text=text)

    assert elements
    assert not any(isinstance(element, Address) for element in elements)


def test_partition_text_keeps_a_sentence_that_starts_with_an_email_address_narrative():
    text = (
        "billing@example.com\n"
        "\n"
        "billing@example.com is the address for every invoice question you have."
    )

    elements = partition_text(text=text)

    assert elements == [
        EmailAddress(text="billing@example.com"),
        NarrativeText(
            text="billing@example.com is the address for every invoice question you have."
        ),
    ]


def test_partition_text_groups_broken_paragraphs():
    text = (
        "The big brown fox\n"
        "was walking down the lane.\n"
        "\n"
        "At the end of the lane,\n"
        "the fox met a bear."
    )

    elements = partition_text(text=text, paragraph_grouper=group_broken_paragraphs)

    assert elements == [
        NarrativeText(text="The big brown fox was walking down the lane."),
        NarrativeText(text="At the end of the lane, the fox met a bear."),
    ]
    for element in elements:
        assert element.metadata.filename is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Phone: 555-123-4567\n\nEnd", ["Phone: 555-123-4567", "End"]),
        ("SSN: 123-45-6789\n\nEnd", ["SSN: 123-45-6789", "End"]),
        ("Date: 2026-08-19\n\nEnd", ["Date: 2026-08-19", "End"]),
        ("Card: 4111-1111-1111-1111\n\nEnd", ["Card: 4111-1111-1111-1111", "End"]),
        (
            "IBAN: GB29-NWBK-6016-1331-9268-19\n\nEnd",
            ["IBAN: GB29-NWBK-6016-1331-9268-19", "End"],
        ),
        (
            "trace_id: 550e8400-e29b-41d4-a716-446655440000\n\nEnd",
            ["trace_id: 550e8400-e29b-41d4-a716-446655440000", "End"],
        ),
        ("Contact: Jean-Luc Picard\n\nEnd", ["Contact: Jean-Luc Picard", "End"]),
        ("name: my-service\n\nEnd", ["name: my-service", "End"]),
        (
            "2026-08-19 ERROR conn-pool-3 failed\n\nEnd",
            ["2026-08-19 ERROR conn-pool-3 failed", "End"],
        ),
        # -- CJK text never satisfies the space-separated `all_lines_short` guard --
        ("連絡先：090-1234-5678\n\n住所：東京", ["連絡先：090-1234-5678", "住所：東京"]),
        # -- en-dash (U+2013) is ambiguous in the same way as U+002D --
        ("Range: 10–20\n\nEnd", ["Range: 10–20", "End"]),
    ],
)
def test_partition_text_does_not_split_hyphenated_values(text: str, expected: list[str]):
    """A hyphen is intra-word punctuation, not an unanchored bullet delimiter."""
    assert [e.text for e in partition_text(text=text)] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- unambiguous bullet glyphs still split inline --
        (
            "Shopping list\n\n• milk • eggs • bread\n\nDone",
            ["Shopping list", "milk", "eggs", "bread", "Done"],
        ),
        # -- dash bullets at line start are still bullets --
        (
            "Agenda\n\n- first item here\n- second item here\n\nDone",
            ["Agenda", "first item here", "second item here", "Done"],
        ),
        # -- ...and a hyphen inside such an item is left alone --
        (
            "Agenda\n\n- deploy my-service now\n- check state-of-the-art\n\nDone",
            ["Agenda", "deploy my-service now", "check state-of-the-art", "Done"],
        ),
        # -- indented/nested dash bullets still split --
        (
            "Agenda\n\n- top one\n  - nested my-service\n\nDone",
            ["Agenda", "top one", "nested my-service", "Done"],
        ),
        # -- indentation in extracted text is not always an ASCII space: NO-BREAK SPACE
        # -- (U+00A0), EM SPACE (U+2003) and a tab must all read as indentation --
        (
            "Agenda\n\n- top one\n\u00a0- nbsp nested\n\u2003- em nested\n\t- tab nested\n\nDone",
            ["Agenda", "top one", "nbsp nested", "em nested", "tab nested", "Done"],
        ),
        # -- en-dash bullets at line start still split --
        (
            "Agenda\n\n– first item here\n– second item here\n\nDone",
            ["Agenda", "first item here", "second item here", "Done"],
        ),
        # -- the small square that LibreOffice and Word use for nested list items --
        (
            "Agenda\n\n▪ first item here\n▪ second item here\n\nDone",
            ["Agenda", "first item here", "second item here", "Done"],
        ),
        # -- NOTE: declared behavior change. Inline dash bullets on a single line no
        # -- longer split. Keeping hyphenated identifiers intact is worth the trade.
        ("Agenda\n\n- one - two - three\n\nDone", ["Agenda", "one - two - three", "Done"]),
    ],
)
def test_partition_text_still_recognizes_bullets(text: str, expected: list[str]):
    assert [e.text for e in partition_text(text=text)] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- a leading minus sign is not a bullet; stripping it flips the value --
        ("-123.45\n\nDone", [("Text", "-123.45"), ("Title", "Done")]),
        ("–10 °C\n\nDone", [("Text", "–10 °C"), ("Title", "Done")]),
        ("-5\n\nDone", [("Text", "-5"), ("Title", "Done")]),
        # -- a bullet is separated from the item it introduces; this is not --
        ("-item\n\nDone", [("Title", "-item"), ("Title", "Done")]),
        # -- ...whereas an unambiguous glyph needs no separator --
        ("•item\n\nDone", [("ListItem", "item"), ("Title", "Done")]),
        # -- a separated dash is still a bullet --
        ("- item\n\nDone", [("ListItem", "item"), ("Title", "Done")]),
        # -- a lone dash is an empty bullet and is dropped entirely; this exercises the
        # -- end-of-text branch of the qualifier and `_is_empty_bullet` --
        ("-\n\nDone", [("Title", "Done")]),
        ("–\n\nDone", [("Title", "Done")]),
    ],
)
def test_partition_text_does_not_mistake_signs_for_bullets(
    text: str, expected: list[tuple[str, str]]
):
    assert [(type(e).__name__, e.text) for e in partition_text(text=text)] == expected


# -- "\u25aa" starts a list item only at the start of a line; inside a line it separates text --
@pytest.mark.parametrize("ending", ["", "\n\nEnd"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Home \u25aa About \u25aa Contact", [Title("Home \u25aa About \u25aa Contact")]),
        ("\u2022 Home \u25aa About \u25aa Contact", [ListItem("Home \u25aa About \u25aa Contact")]),
        ("\u25aa Home \u25aa About \u25aa Contact", [ListItem("Home \u25aa About \u25aa Contact")]),
        (
            "\u25aa Home \u25aa About\n\u25aa Contact",
            [ListItem("Home \u25aa About"), ListItem("Contact")],
        ),
        ("\u2022 a\n  \u25aa b\n  \u25aa c", [ListItem("a"), ListItem("b"), ListItem("c")]),
        # -- right after another bullet it is the text of that item --
        ("\u2022\u25aa item", [ListItem("\u25aa item")]),
        (
            "\u2022\u25aa milk\n\u2022\u25aa bread",
            [ListItem("\u25aa milk"), ListItem("\u25aa bread")],
        ),
        (
            "\u2022\u25aa two bottles of fresh whole milk\n"
            "\u2022\u25aa one large loaf of rye bread",
            [
                ListItem("\u25aa two bottles of fresh whole milk"),
                ListItem("\u25aa one large loaf of rye bread"),
            ],
        ),
        (
            "Ingredients\n\u25aa milk\n\u25aa bread",
            [Title("Ingredients"), ListItem("milk"), ListItem("bread")],
        ),
        (
            "Shopping list:\n\u25aa milk\n\u25aa bread",
            [Title("Shopping list:"), ListItem("milk"), ListItem("bread")],
        ),
        (
            "Shopping list:\n\u25aa milk \u25aa skimmed\n\u25aa bread",
            [Title("Shopping list:"), ListItem("milk \u25aa skimmed"), ListItem("bread")],
        ),
        (
            "Shopping list:\n\u25aa two bottles of fresh whole milk\n"
            "\u25aa one large loaf of rye bread",
            [
                Title("Shopping list:"),
                ListItem("two bottles of fresh whole milk"),
                ListItem("one large loaf of rye bread"),
            ],
        ),
    ],
)
def test_partition_text_reads_a_small_square_as_a_bullet_only_at_a_line_start(
    text: str, expected: list[Text], ending: str
):
    elements = partition_text(text=text + ending)
    assert elements == expected + ([Title("End")] if ending else [])


@pytest.mark.parametrize("ending", ["", "\n\nEnd"])
@pytest.mark.parametrize(
    "items", [("Python", "pip"), ("a recent version of Python", "a recent version of pip")]
)
@pytest.mark.parametrize(
    ("before", "expected"),
    [
        # -- without whitespace after it, the square is text --
        ("\u25aaOverview", [Title("\u25aaOverview")]),
        ("Notes\n\u25aaOverview", [Title("Notes"), Title("\u25aaOverview")]),
        ("\u25aa Overview", [ListItem("Overview")]),
        ("Notes\n\u25aa Overview", [Title("Notes"), ListItem("Overview")]),
    ],
)
def test_partition_text_splits_off_a_list_after_a_small_square_line(
    before: str, expected: list[Text], items: tuple[str, str], ending: str
):
    text = f"{before}\nRequirements:\n\u2022 {items[0]}\n\u2022 {items[1]}{ending}"

    assert partition_text(text=text) == [
        *expected,
        Title("Requirements:"),
        *(ListItem(item) for item in items),
        *([Title("End")] if ending else []),
    ]


@pytest.mark.parametrize("ending", ["", "\n\nEnd"])
@pytest.mark.parametrize("lead_in", ["", "Notes\n", "Notes:\n"])
@pytest.mark.parametrize(
    "items",
    [
        ["*important* item"],
        ["torque 10 N\u00b7m", "3 * 4", "3 \u2219 4"],
    ],
)
def test_partition_text_keeps_symbols_inside_a_small_square_item(
    items: list[str], lead_in: str, ending: str
):
    text = lead_in + "\n".join(f"\u25aa {item}" for item in items) + ending

    assert partition_text(text=text) == [
        *([Title(lead_in.strip())] if lead_in else []),
        *(ListItem(item) for item in items),
        *([Title("End")] if ending else []),
    ]


@pytest.mark.parametrize("ending", ["", "\n\nEnd"])
@pytest.mark.parametrize("glyph", ["*", "\u00b7", "\u2219"])
@pytest.mark.parametrize("space", ["", " "])
@pytest.mark.parametrize(
    "items",
    [
        ("a", "item", "other"),
        ("a torque of 10 N\u00b7m", "3 * 4 is twelve", "an *important* item"),
        ("two bottles of fresh whole milk", "one large loaf of rye bread", "a dozen brown eggs"),
    ],
)
def test_partition_text_splits_symbol_bullets_after_a_small_square_item(
    items: tuple[str, str, str], space: str, glyph: str, ending: str
):
    first, second, third = items
    text = f"\u25aa {first}\n{glyph}{space}{second}\n  {glyph}{space}{third}{ending}"

    assert partition_text(text=text) == [
        *(ListItem(item) for item in items),
        *([Title("End")] if ending else []),
    ]


@pytest.mark.parametrize("emphasis", ["*very* important", "**very** important", "*very\nmuch* so"])
def test_partition_text_keeps_emphasis_that_starts_a_line_in_a_small_square_item(emphasis: str):
    text = f"\u25aa the next line is\n{emphasis}\n*end\n\nEnd"

    assert partition_text(text=text) == [
        ListItem("the next line is " + emphasis.replace("\n", " ")),
        ListItem("end"),
        Title("End"),
    ]


def test_partition_text_keeps_symbols_inside_long_small_square_items():
    text = (
        "\u25aa a torque of 10 N\u00b7m for each bolt\n"
        "\u25aa the next line is\n*very* important\n"
        "* end\n\nEnd"
    )

    assert partition_text(text=text) == [
        ListItem("a torque of 10 N\u00b7m for each bolt"),
        ListItem("the next line is *very* important"),
        ListItem("end"),
        Title("End"),
    ]


def test_partition_text_keeps_signs_on_lines_wrapped_under_a_bullet():
    """Continuation lines starting with a negative number keep their sign.

    They are folded into the bullet item above rather than each becoming a bullet whose
    minus sign is stripped.
    """
    text = "- readings\n-5 °C\n-10 °C\n\nDone"

    assert [(type(e).__name__, e.text) for e in partition_text(text=text)] == [
        ("ListItem", "readings -5 °C -10 °C"),
        ("Title", "Done"),
    ]


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SELECT * FROM users\n", ["SELECT * FROM users"]),
        ("SELECT * FROM users WHERE id\n", ["SELECT * FROM users WHERE id"]),
        ("Torque\n\n10 N\u00b7m\n\nEnd", ["Torque", "10 N\u00b7m", "End"]),
        ("Area\n\n3 \u2219 4\n\nEnd", ["Area", "3 \u2219 4", "End"]),
        (
            "紹介\n\nレオナルド\u00b7ダ\u00b7ヴィンチはイタリアの芸術家です。\n\n終",
            ["紹介", "レオナルド\u00b7ダ\u00b7ヴィンチはイタリアの芸術家です。", "終"],
        ),
        ("Price: 5 * 3 = 15\nTax: 2\n", ["Price: 5 * 3 = 15", "Tax: 2"]),
        ("Total *\nTax: 2\n", ["Total *", "Tax: 2"]),
        (
            "Steps to follow:\n* multiply w * h first\n* done\n",
            ["Steps to follow:", "multiply w * h first", "done"],
        ),
        # -- NOTE: declared behavior change. A "·" between the items of one line no longer
        # -- splits it, because it can't be told from the "·" of "10 N·m"; "•" still does.
        ("List: \u00b7 milk \u00b7 eggs\n", ["List: \u00b7 milk \u00b7 eggs"]),
    ],
)
def test_partition_text_keeps_a_symbol_inside_a_short_line(
    text: str, expected: list[str], sep: str
):
    """`*`, `·` and `∙` inside a line are content, not bullets."""
    assert [e.text for e in partition_text(text=text.replace("\n", sep))] == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Steps:\n* first\n* second\n",
            [("Title", "Steps:"), ("Title", "first"), ("Title", "second")],
        ),
        (
            "Steps:\n  \u00b7 first\n  \u00b7 second\n",
            [("Title", "Steps:"), ("Title", "first"), ("Title", "second")],
        ),
        ("• a\n• b\n", [("ListItem", "a"), ("ListItem", "b")]),
        ("• milk • eggs\n", [("ListItem", "milk"), ("ListItem", "eggs")]),
        ("List: • milk • eggs\n", [("Title", "List:"), ("Title", "milk"), ("Title", "eggs")]),
        # -- a line that starts with "e " can be an OCR bullet --
        ("e first\ne second\n", [("ListItem", "first"), ("ListItem", "second")]),
        # -- a separator line directly under short text leaves no element --
        ("Intro\n* * *\nMore text\n", [("Title", "Intro"), ("Title", "More text")]),
        ("Intro\n***\nMore\n", [("Title", "Intro"), ("Text", "**"), ("Title", "More")]),
        ("Intro\n** x\nMore\n", [("Title", "Intro"), ("Title", "x"), ("Title", "More")]),
        # -- a paragraph that starts with a bullet is still split at each symbol --
        ("*p = 2 * 3;\n", [("ListItem", "p = 2"), ("ListItem", "3;")]),
    ],
)
def test_partition_text_still_reads_a_symbol_at_the_start_of_a_line_as_a_bullet(
    text: str, expected: list[tuple[str, str]], sep: str
):
    elements = partition_text(text=text.replace("\n", sep))

    assert [(type(e).__name__, e.text) for e in elements] == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
def test_partition_text_keeps_a_symbol_inside_a_short_line_of_a_file(tmp_path, sep: str):
    path = tmp_path / "area.txt"
    path.write_bytes("Area\n\nw * h\n\n10 N\u00b7m\n".replace("\n", sep).encode("utf-8"))

    elements = partition_text(filename=str(path), encoding="utf-8")

    assert [e.text for e in elements] == ["Area", "w * h", "10 N\u00b7m"]


def test_partition_text_keeps_short_unrelated_lines_separate():
    """The Apache-License case the comment in `group_broken_paragraphs` cites."""
    text = "Apache License\nVersion 2.0, January 2004\nhttp://www.apache.org/licenses/\n\nEnd"

    assert [e.text for e in partition_text(text=text)] == [
        "Apache License",
        "Version 2.0, January 2004",
        "http://www.apache.org/licenses/",
        "End",
    ]


def test_partition_text_splits_long_text():
    elements = partition_text(example_doc_path("norwich-city.txt"))
    assert len(elements) > 0
    assert elements[0].text.startswith("Iwan Roberts")
    assert elements[-1].text.endswith("External links")


def test_partition_text_doesnt_get_page_breaks():
    text = "--------------------"
    elements = partition_text(text=text)
    assert len(elements) == 1
    assert elements[0].text == text
    assert not isinstance(elements[0], ListItem)


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_text_from_filename_gets_filename_metadata_from_file_path():
    elements = partition_text(example_doc_path("fake-text.txt"))

    assert all(e.metadata.filename == "fake-text.txt" for e in elements)
    assert all(e.metadata.file_directory == example_doc_path("") for e in elements)


def test_partition_text_from_file_gets_filename_metadata_None():
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f)

    assert all(e.metadata.filename is None for e in elements)
    assert all(e.metadata.file_directory is None for e in elements)


def test_partition_text_from_filename_prefers_metadata_filename():
    elements = partition_text(example_doc_path("fake-text.txt"), metadata_filename="a/b/c.txt")

    assert all(e.metadata.filename == "c.txt" for e in elements)
    assert all(e.metadata.file_directory == "a/b" for e in elements)


def test_partition_text_from_file_prefers_metadata_filename():
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f, metadata_filename="d/e/f.txt")

    assert all(e.metadata.filename == "f.txt" for e in elements)
    assert all(e.metadata.file_directory == "d/e" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_text_gets_the_TXT_MIME_type_in_metadata_filetype():
    TXT_MIME_TYPE = "text/plain"
    elements = partition_text(example_doc_path("fake-text.txt"))
    assert all(e.metadata.filetype == TXT_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{TXT_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


def test_partition_text_prefers_metadata_file_type():
    elements = partition_text(example_doc_path("README.md"), metadata_file_type=FileType.MD)
    assert all(e.metadata.filetype == "text/markdown" for e in elements), (
        f"Expected all elements to have 'text/markdown' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_text_from_file_path_gets_last_modified_from_filesystem(mocker: MockerFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.text.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_text(example_doc_path("fake-text.txt"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_text_from_file_gets_last_modified_None():
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_text_from_text_gets_last_modified_None():
    with open(example_doc_path("fake-text.txt")) as f:
        text = f.read()

    elements = partition_text(text=text)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_text_from_file_path_prefers_metadata_last_modified(mocker: MockerFixture):
    filesystem_last_modified = "2029-07-05T09:24:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.text.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_text(
        example_doc_path("fake-text.txt"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_text_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("fake-text.txt"), "rb") as f:
        elements = partition_text(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_text_from_text_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("fake-text.txt")) as f:
        text = f.read()

    elements = partition_text(text=text, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# ------------------------------------------------------------------------------------------------


def test_Text_element_assigns_id_hashes_that_are_unique_and_deterministic():
    ids = [element.id for element in partition_text(text="hello\nhello\nhello")]
    assert ids == [
        "8657c0ec31a4cfc822f6cd4a5684cafd",
        "72aefb4a12be063ad160931fdb380163",
        "ba8c1a216ca585aecdd365a72e6124f1",
    ]


def test_Text_element_assings_UUID_when_unique_element_ids_is_True():
    elements = partition_text(text="hello\nhello\nhello", unique_element_ids=True)

    for element in elements:
        assert uuid.UUID(element.id, version=4)

        # Test that the element is JSON serializable. This should run without an error
        json.dumps(element.to_dict())


@pytest.mark.parametrize(
    ("file_name", "encoding"),
    [
        ("fake-text.txt", "utf-8"),
        ("fake-text.txt", None),
        ("fake-text-utf-16-be.txt", "utf-16-be"),
    ],
)
def test_partition_text_with_json(file_name: str, encoding: str | None):
    elements = partition_text(example_doc_path(file_name), encoding=encoding)
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_on_partition_text():
    filename = example_doc_path("book-war-and-peace-1p.txt")
    elements = partition_text(filename=filename)
    chunk_elements = partition_text(filename, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)
    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_text_element_metadata_has_languages():
    elements = partition_text(example_doc_path("norwich-city.txt"))
    assert elements[0].metadata.languages == ["eng"]


def test_partition_text_respects_detect_language_per_element():
    elements = partition_text(
        example_doc_path("language-docs/eng_spa_mult.txt"), detect_language_per_element=True
    )

    langs = [element.metadata.languages for element in elements]

    assert langs == [["eng"], ["spa", "eng"], ["eng"], ["eng"], ["spa"]]


def test_partition_text_respects_languages_arg():
    elements = partition_text(example_doc_path("norwich-city.txt"), languages=["deu"])
    assert elements[0].metadata.languages == ["deu"]


def test_partition_text_element_metadata_raises_TypeError():
    with pytest.raises(TypeError):
        partition_text(example_doc_path("norwich-city.txt"), languages="eng")


def test_partition_text_keeps_languages_arg_on_short_ascii_text():
    elements = partition_text(text="Bonjour le monde", languages=["fra"])
    assert [e.metadata.languages for e in elements] == [["fra"]]


def test_partition_text_detects_more_than_3_languages():
    elements = partition_text(
        example_doc_path("language-docs/UDHR_first_article_all.txt"),
        detect_language_per_element=True,
    )
    langs = [e.metadata.languages[0] for e in elements if e.metadata.languages]
    assert len(langs) > 10


@pytest.mark.parametrize(
    "paragraphs",
    [
        [
            "भारत एक विशाल देश है। इसकी राजधानी नई दिल्ली है।",
            "हिंदी सबसे अधिक बोली जाने वाली भाषा है। गंगा पवित्र नदी है।",
            "हिमालय उत्तर में स्थित है। वह बहुत ऊँचा है।",
            "मुंबई देश की आर्थिक राजधानी मानी जाती है। यहाँ फिल्में बनती हैं।",
            "दिल्ली में सरकार की बैठकें होती हैं। संसद भी यहीं है।",
            "किसान खेतों में मेहनत करते हैं। वे अनाज उगाते हैं।",
        ],
        [
            "বাংলা একটি সুন্দর ভাষা। এটি অনেক মানুষ বলে।",
            "কলকাতা পশ্চিমবঙ্গের রাজধানী। এখানে অনেক মানুষ থাকে।",
            "রবীন্দ্রনাথ ঠাকুর নোবেল পুরস্কার পেয়েছিলেন। তিনি কবি ছিলেন।",
        ],
    ],
    ids=["hindi", "bengali"],
)
def test_partition_text_classifies_hindi_and_bengali_paragraphs_as_narrative_text(paragraphs):
    elements = partition_text(text="\n\n".join(paragraphs))

    assert elements == [NarrativeText(text=paragraph) for paragraph in paragraphs]


# -- Combining marks count as letters in every script. These are not split into sentences by the
# -- danda rule, so a paragraph is narrative only if the English tagger finds a verb in it. --
@pytest.mark.parametrize(
    ("text", "expected_type"),
    [
        (
            # -- UDHR article 1 --
            "മനുഷ്യരെല്ലാവരും തുല്യാവകാശങ്ങളോടും അന്തസ്സോടും സ്വാതന്ത്ര്യത്തോടുംകൂടി ജനിച്ചിട്ടുള്ളവരാണ്\u200c. "
            "അന്യോന്യം ഭ്രാതൃഭാവത്തോടെ പെരുമാറുവാനാണ്\u200c മനുഷ്യന്നു വിവേകബുദ്ധിയും മനസ്സാക്ഷിയും സിദ്ധമായിരിക്കുന്നത്\u200c.",
            NarrativeText,
        ),
        (
            "မြန်မာနိုင်ငံသည် အရှေ့တောင်အာရှတွင် တည်ရှိသည်။ နေပြည်တော်သည် မြန်မာနိုင်ငံ၏ မြို့တော် ဖြစ်သည်။",
            NarrativeText,
        ),
        ("မြန်မာနိုင်ငံ", Title),
    ],
    ids=["malayalam-paragraph", "burmese-paragraph", "burmese-short-line"],
)
def test_partition_text_classifies_mark_dense_scripts(text, expected_type):
    assert partition_text(text=text) == [expected_type(text=text)]


@pytest.mark.parametrize("text", ["⭐️⭐️⭐️⭐️⭐️", "1️⃣ 2️⃣ 3️⃣"])
def test_partition_text_keeps_emoji_only_lines_as_text(text):
    assert partition_text(text=text) == [Text(text=text)]
