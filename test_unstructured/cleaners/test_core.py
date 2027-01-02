import re
import sys

import pytest

from unstructured.cleaners import core


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "\x88This text contains non-ascii characters!\x88",
            "This text contains non-ascii characters!",
        ),
        ("\x93A lovely quote!\x94", "A lovely quote!"),
        ("● An excellent point! ●●●", " An excellent point! "),
        ("Item\xa01A", "Item1A"),
        ("Our dog&apos;s bowl.", "Our dog&apos;s bowl."),
        ("5 w=E2=80=99s", "5 w=E2=80=99s"),
    ],
)
def test_clean_non_ascii_chars(text, expected):
    assert core.clean_non_ascii_chars(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("● An excellent point!", "An excellent point!"),
        ("● An excellent point! ●●●", "An excellent point! ●●●"),
        ("An excellent point!", "An excellent point!"),
        ("Morse code! ●●●", "Morse code! ●●●"),
        ("– An EN DASH bullet point!", "An EN DASH bullet point!"),
        ("\u2013 Another EN DASH bullet!", "Another EN DASH bullet!"),
        ("Text with – inside", "Text with – inside"),
        ("- A HYPHEN bullet point!", "A HYPHEN bullet point!"),
        ("Text with a my-service hyphen inside", "Text with a my-service hyphen inside"),
        # -- a sign is not a bullet: it is not separated from what follows it --
        ("-123.45", "-123.45"),
        ("–10 °C", "–10 °C"),
        ("-5", "-5"),
        ("-item", "-item"),
        ("-", ""),  # a lone dash is an empty bullet: the end-of-text branch
    ],
)
def test_clean_bullets(text, expected):
    assert core.clean_bullets(text=text) == expected
    assert core.clean(text=text, bullets=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. Introduction:", "Introduction:"),
        ("a. Introduction:", "Introduction:"),
        ("20.3 Morse code ●●●", "Morse code ●●●"),
        ("5.3.1 Convolutional Networks ", "Convolutional Networks"),
        ("D.b.C Recurrent Neural Networks", "Recurrent Neural Networks"),
        ("2.b.1 Recurrent Neural Networks", "Recurrent Neural Networks"),
        ("eins. Neural Networks", "eins. Neural Networks"),
        ("bb.c Feed Forward Neural Networks", "Feed Forward Neural Networks"),
        ("aaa.ccc Metrics", "aaa.ccc Metrics"),
        (" version = 3.8", " version = 3.8"),
        ("1 2. 3 4", "1 2. 3 4"),
        ("1) 2. 3 4", "1) 2. 3 4"),
        ("2,3. Morse code 3. ●●●", "2,3. Morse code 3. ●●●"),
        ("1..2.3 four", "1..2.3 four"),
        ("Fig. 2: The relationship", "Fig. 2: The relationship"),
        ("23 is everywhere", "23 is everywhere"),
        ("", ""),
        ("   ", "   "),
        ("\n", "\n"),
    ],
)
def test_clean_ordered_bullets(text, expected):
    assert core.clean_ordered_bullets(text=text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The æther is a classic element.", "The aether is a classic element."),
        ("In old texts, Æsop's fables are", "In old texts, AEsop's fables are"),
        ("The buﬀer zone is there.", "The buffer zone is there."),
        ("The ﬁle was found in the system.", "The file was found in the system."),
        ("She had a ﬂower in her hair.", "She had a flower in her hair."),
        ("The coﬃn was placed in the grave.", "The coffin was placed in the grave."),
        ("The buﬄe zone was clearly marked.", "The buffle zone was clearly marked."),
        ("The laﬅ chapter was the best.", "The last chapter was the best."),
        ("The symbol ʪ is very rare.", "The symbol ls is very rare."),
        ("The word 'cœur' means 'heart' in French.", "The word 'coeur' means 'heart' in French."),
        ("The word 'Œuvre' refers to the works", "The word 'OEuvre' refers to the works"),
        ("The ȹ symbol is used in some contexts.", "The qp symbol is used in some contexts."),
        ("The poﬆman delivers mail daily.", "The postman delivers mail daily."),
        (
            "The symbol ʦ can be found in certain alphabets.",
            "The symbol ts can be found in certain alphabets.",
        ),
    ],
)
def test_clean_ligatures(text, expected):
    assert core.clean_ligatures(text=text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\x93A lovely quote!\x94", "“A lovely quote!”"),
        ("\x91A lovely quote!\x92", "‘A lovely quote!’"),
        ("Our dog&apos;s bowl.", "Our dog's bowl."),
        # UTF-8 en dash (E2 80 93) and em dash (E2 80 94) decoded with the wrong codec
        ("pages 10â\x80“12", "pages 10–12"),
        ("wait â\x80” no", "wait — no"),
        # The same dashes as they arrive: UTF-8 bytes decoded as Latin-1
        ("pages 10–12".encode().decode("latin-1"), "pages 10–12"),
        ("wait — no".encode().decode("latin-1"), "wait — no"),
        # Quotation marks that arrive the same way
        ("“A lovely quote!”".encode().decode("latin-1"), "“A lovely quote!”"),
        ("„A lovely quote!‟".encode().decode("latin-1"), "„A lovely quote!‟"),
        ("‚A lovely quote!‛".encode().decode("latin-1"), "‚A lovely quote!‛"),
        ("• Next item".encode().decode("latin-1"), "• Next item"),
        ("Costs† and fees‡".encode().decode("latin-1"), "Costs† and fees‡"),
        ("‹quoted›".encode().decode("latin-1"), "‹quoted›"),
        # The right single quotation mark is also the apostrophe and becomes a straight one
        ("‘Our dog’s bowl.".encode().decode("latin-1"), "‘Our dog's bowl."),
    ],
)
def test_replace_unicode_quotes(text, expected):
    assert core.replace_unicode_quotes(text=text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("5 w=E2=80=99s", "5 w’s")],
)
def test_replace_mime_encodings(text, expected):
    assert core.replace_mime_encodings(text=text) == expected


def test_replace_mime_encodings_works_with_different_encodings():
    text = "5 w=E2=80-99s=E2=80-92"
    assert core.replace_mime_encodings(text=text, encoding="latin-1") == "5 wâ\x80-99sâ\x80-92"


def test_replace_mime_encodings_works_with_right_to_left_encodings():
    text = "=EE=E0=E9=E4"
    assert core.replace_mime_encodings(text=text, encoding="iso-8859-8") == "מאיה"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("“A lovely quote!”", "A lovely quote"),
        ("‘A lovely quote!’", "A lovely quote"),
        ("'()[]{};:'\",.?/\\-_", ""),
    ],
)
def test_remove_punctuation(text, expected):
    assert core.remove_punctuation(text) == expected


@pytest.mark.parametrize(
    ("exclude_punctuation", "expected"),
    [
        (["!"], "Hello world! 3 + 4 ~ 7"),
        (["~", "+"], "Hello world 3 + 4 ~ 7"),
        (["!", "!"], "Hello world! 3 + 4 ~ 7"),
    ],
)
def test_remove_sentence_punctuation_excludes(exclude_punctuation, expected):
    text = "Hello, world! 3 + 4 ~ 7."
    assert core.remove_sentence_punctuation(text, exclude_punctuation) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("RISK\n\nFACTORS", "RISK FACTORS"),
        ("Item\xa01A", "Item 1A"),
        ("  Risk factors ", "Risk factors"),
        ("Risk   factors ", "Risk factors"),
        ("RISK\r\nFACTORS", "RISK FACTORS"),
        ("RISK\rFACTORS", "RISK FACTORS"),
        ("ITEM\t1.\tBUSINESS", "ITEM 1. BUSINESS"),
        ("Line\x0bfeed", "Line feed"),
        ("Page\x0cbreak", "Page break"),
        ("\u3000Hello\n", "Hello"),
        ("Hello \u2003", "Hello"),
    ],
)
def test_clean_extra_whitespace(text, expected):
    assert core.clean_extra_whitespace(text) == expected
    assert core.clean(text=text, extra_whitespace=True) == expected
    cleaned, moved = core.clean_extra_whitespace_with_index_run(text)
    assert cleaned == expected
    assert len(moved) == len(text)
    # The index loop returns -1 for a position inside stripped leading whitespace,
    # so only non-whitespace characters are checked against the cleaned text.
    for index, char in enumerate(text):
        if char.isspace() or char == "\xa0":
            continue
        adjusted = core.index_adjustment_after_clean_extra_whitespace(index, moved)
        assert 0 <= adjusted < len(cleaned)
        assert cleaned[adjusted] == char


def test_whitespace_index_adjustment_keeps_a_link_before_a_later_tab_collapse():
    """A link start is an original index, and a later tab collapse must not move it.

    ``B`` in ``A    B\\t\\tC`` is original index 5 and cleaned index 2.
    """
    text = "A    B\t\tC\n"
    cleaned, moved = core.clean_extra_whitespace_with_index_run(text)

    assert cleaned == "A B C"
    assert core.index_adjustment_after_clean_extra_whitespace(0, moved) == 0
    assert cleaned[0] == "A"
    assert text.index("B") == 5
    assert core.index_adjustment_after_clean_extra_whitespace(5, moved) == 2
    assert cleaned[2] == "B"
    assert core.index_adjustment_after_clean_extra_whitespace(text.index("C"), moved) == 4
    assert cleaned[4] == "C"


def test_whitespace_index_adjustment_maps_text_after_leading_tabs():
    """Leading tabs are stripped; the following text still maps onto the cleaned string."""
    text = "\t\tLink\t\tmore"
    cleaned, moved = core.clean_extra_whitespace_with_index_run(text)

    assert cleaned == "Link more"
    link_at = text.index("Link")
    assert core.index_adjustment_after_clean_extra_whitespace(link_at, moved) == 0
    more_at = text.index("more")
    assert core.index_adjustment_after_clean_extra_whitespace(more_at, moved) == cleaned.index(
        "more"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Risk-factors", "Risk factors"),
        ("Risk – factors", "Risk   factors"),
        ("Risk\u2013factors", "Risk factors"),
        ("Risk factors-\u2013", "Risk factors"),
    ],
)
def test_clean_dashes(text, expected):
    assert core.clean_dashes(text) == expected
    assert core.clean(text=text, dashes=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Item 1A:", "Item 1A"),
        ("Item 1A;", "Item 1A"),
        ("Item 1A.", "Item 1A"),
        ("Item 1A,", "Item 1A"),
        ("Item, 1A: ", "Item, 1A"),
    ],
)
def test_clean_trailing_punctuation(text, expected):
    assert core.clean_trailing_punctuation(text) == expected
    assert core.clean(text=text, trailing_punctuation=True) == expected


@pytest.mark.parametrize(
    ("text", "pattern", "ignore_case", "strip", "expected"),
    [
        ("SUMMARY: A great SUMMARY", r"(SUMMARY|DESC):", False, True, "A great SUMMARY"),
        ("DESC: A great SUMMARY", r"(SUMMARY|DESC):", False, True, "A great SUMMARY"),
        ("SUMMARY: A great SUMMARY", r"(SUMMARY|DESC):", False, False, " A great SUMMARY"),
        ("summary: A great SUMMARY", r"(SUMMARY|DESC):", True, True, "A great SUMMARY"),
        ("SUMMARY: A great DESC: line", r"SUMMARY:|DESC:", False, True, "A great DESC: line"),
        ("A great DESC: line", r"SUMMARY:|DESC:", False, True, "A great DESC: line"),
        ("summary: A great SUMMARY", r"(?i)summary:", False, True, "A great SUMMARY"),
        ("A great SUMMARY", r"(?i)summary:", False, True, "A great SUMMARY"),
        ("desc: A SUMMARY: line", r"(?i)summary:|desc:", False, True, "A SUMMARY: line"),
        ("summary: A great SUMMARY", r"(?# prefix)(?i)summary:", False, True, "A great SUMMARY"),
        ("A great SUMMARY", r"(?# prefix)(?i)summary:", False, True, "A great SUMMARY"),
        ("desc: A SUMMARY: x", "(?x) # label\n(?i) summary: | desc:", False, True, "A SUMMARY: x"),
    ],
)
def test_clean_prefix(text, pattern, ignore_case, strip, expected):
    assert core.clean_prefix(text, pattern, ignore_case, strip) == expected


@pytest.mark.parametrize(
    ("text", "pattern", "ignore_case", "strip", "expected"),
    [
        ("The END! END", r"(END|STOP)", False, True, "The END!"),
        ("The END! STOP", r"(END|STOP)", False, True, "The END!"),
        ("The END! END", r"(END|STOP)", False, False, "The END! "),
        ("The END! end", r"(END|STOP)", True, True, "The END!"),
        ("The END sign. STOP", r"END|STOP", False, True, "The END sign."),
        ("The END sign.", r"END|STOP", False, True, "The END sign."),
        ("Report END", r"(?i)end", False, True, "Report"),
        ("Report", r"(?i)end", False, True, "Report"),
        ("The end sign. stop", r"(?i)end|stop", False, True, "The end sign."),
        ("Report END\nNext", r"(?m)END", False, True, "Report \nNext"),
        ("Report END", r"(?i)(?s)end", False, True, "Report"),
        ("Report END", r"(?i:end)", False, True, "Report"),
        ("Report END end", r"(?x) end  # lower-case only", False, True, "Report END"),
        ("Report END", r"(?# suffix)(?i)end", False, True, "Report"),
        ("Report", r"(?# suffix)(?i)end", False, True, "Report"),
        ("Report END", r"(?i)(?# between)(?s)end", False, True, "Report"),
        ("Report END", "(?x)  # readable expression\n(?i) end", False, True, "Report"),
        ("Report", "(?x)  # readable expression\n(?i) end", False, True, "Report"),
        ("The end sign. stop", "(?x) (?i) end | stop", False, True, "The end sign."),
        ("Report END", r"(?#\))(?i)end", False, False, "Report "),
        ("Report", r"(?#\))(?i)end", False, False, "Report"),
        ("Report END", r"(?#\\)(?i)end", False, False, "Report "),
        ("Report END", r"(?#\\\))(?i)end", False, False, "Report "),
        ("Report END end", "(?x) # continued \\\n(?i) end", False, False, "Report END end"),
        ("Report END", "(?x) # ends here \\\\\n(?i) end", False, False, "Report "),
    ],
)
def test_clean_postfix(text, pattern, ignore_case, strip, expected):
    assert core.clean_postfix(text, pattern, ignore_case, strip) == expected


@pytest.mark.parametrize(
    ("cleaner", "text", "pattern", "expected"),
    [
        (core.clean_prefix, "END Report", r"(?t)END", " Report"),
        (core.clean_prefix, "Report", r"(?t)END", "Report"),
        (core.clean_postfix, "Report END", r"(?t)END", "Report "),
        (core.clean_postfix, "Report", r"(?t)END", "Report"),
    ],
)
def test_clean_prefix_and_postfix_keep_the_template_flag(cleaner, text, pattern, expected):
    if sys.version_info >= (3, 13):
        with pytest.raises(re.error):
            cleaner(text, pattern, strip=False)
    else:
        assert cleaner(text, pattern, strip=False) == expected


@pytest.mark.parametrize("text", ["keep DELETE here", "nothing to remove"])
@pytest.mark.parametrize(
    ("cleaner", "pattern"),
    [(core.clean_prefix, r")|DELETE("), (core.clean_postfix, r"DELETE)|(")],
)
def test_clean_prefix_and_postfix_reject_malformed_patterns(cleaner, pattern, text):
    with pytest.raises(re.error):
        cleaner(text, pattern, strip=False)


def test_malformed_pattern_leaves_text_element_unchanged():
    from unstructured.documents.elements import Text

    element = Text("keep DELETE here")
    with pytest.raises(re.error):
        element.apply(lambda s: core.clean_postfix(s, r"DELETE)|(", strip=False))
    assert element.text == "keep DELETE here"


def test_group_broken_paragraphs():
    text = """The big red fox
is walking down the lane.

At the end of the lane
the fox met a friendly bear."""

    assert (
        core.group_broken_paragraphs(text)
        == """The big red fox is walking down the lane.

At the end of the lane the fox met a friendly bear."""
    )


def test_group_broken_paragraphs_non_default_settings():
    text = """The big red fox

is walking down the lane.


At the end of the lane

the fox met a friendly bear."""

    para_split_re = re.compile(r"(\s*\n\s*){3}")

    clean_text = core.group_broken_paragraphs(text, paragraph_split=para_split_re)
    assert (
        clean_text
        == """The big red fox is walking down the lane.

At the end of the lane the fox met a friendly bear."""
    )


def test_blank_line_grouper_splits_on_the_default_blank_line():
    text = """The big red fox
is walking down the lane.

At the end of the lane
the fox met a friendly bear."""

    assert (
        core.blank_line_grouper(text)
        == """The big red fox is walking down the lane.

At the end of the lane the fox met a friendly bear."""
    )


def test_blank_line_grouper_splits_on_the_paragraph_split_it_is_given():
    text = """The big red fox

is walking down the lane.


At the end of the lane

the fox met a friendly bear."""

    para_split_re = re.compile(r"(\s*\n\s*){3}")

    assert (
        core.blank_line_grouper(text, paragraph_split=para_split_re)
        == """The big red fox is walking down the lane.

At the end of the lane the fox met a friendly bear."""
    )


def test_group_broken_paragraphs_with_bullets():
    text = """○The big red fox
is walking down the lane.

○At the end of the lane
the fox met a friendly bear."""
    assert core.group_bullet_paragraph(text) == [
        "○The big red fox is walking down the lane. ",
        "○At the end of the lane the fox met a friendly bear.",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- short items, which used to lose their bullets to the short-lines split --
        ("Shopping list:\n• milk\n• bread", "Shopping list:\n\n• milk \n\n• bread"),
        (
            "Tasks:\n\u25cf write the tests\n\u25cf ship it",
            "Tasks:\n\n\u25cf write the tests \n\n\u25cf ship it",
        ),
        ("Items:\n\u25cbitem one\n\u25cbitem two", "Items:\n\n\u25cbitem one \n\n\u25cbitem two"),
        # -- long items, which used to be joined into the lead-in line --
        (
            "Shopping list:\n• fresh milk and cheese from the farm market\n• bread",
            "Shopping list:\n\n• fresh milk and cheese from the farm market \n\n• bread",
        ),
        # -- a spaced sign after the bullet stays part of the item --
        (
            "Allowed temperature offsets for this process:\n• - 5 \u00b0C\n• 0 \u00b0C",
            "Allowed temperature offsets for this process:\n\n• - 5 \u00b0C \n\n• 0 \u00b0C",
        ),
        # -- the next lead-in starts a part of its own, also with indented bullets --
        (
            "Fruits:\n• apple\nVegetables:\n• carrot",
            "Fruits:\n\n• apple\n\nVegetables:\n\n• carrot",
        ),
        (
            "Fruits:\n  • Buy fresh apples from the local orchard\nVegetables:\n  • carrot",
            "Fruits:\n\n• Buy fresh apples from the local orchard\n\nVegetables:\n\n• carrot",
        ),
    ],
)
def test_group_broken_paragraphs_keeps_a_bulleted_list_after_its_lead_in_line(
    text: str, expected: str
):
    assert core.group_broken_paragraphs(text) == expected


@pytest.mark.parametrize(
    "paragraph",
    [
        # -- "-", "*" and "·" can also start a line as a sign, emphasis or an operator --
        "Steps:\n- first\n- second\n",
        "Steps:\n* first\n* second\n",
        "Shopping list:\n\u00b7 milk\n\u00b7 bread\n",
        "Shopping list:\n• milk\n- bread\n",
        "These rules must be followed\n*without exception* in all deployments.\n",
        # -- a bullet inside a line can be an inline item --
        "Shopping list:\n• milk • eggs • bread\n",
        "Shopping list: • fresh milk and eggs\n• bread\n",
        # -- a line that starts with "e " can be an OCR bullet --
        "Steps:\n• first\ne second\n",
        # -- a bullet line without a lead-in line --
        "The results of the experiment were clear\n• nobody in the lab had expected them.\n",
        # -- a line after an item that is not the next lead-in can continue the item or prose --
        "Observations:\n• Ice formed on the lake\nThe temperature dropped overnight.\n",
        "Requirements:\n• install the latest Python release and then\n  configure it\n• pip\n",
    ],
)
def test_split_off_bullet_lists_keeps_an_ambiguous_paragraph_whole(paragraph: str):
    assert core._split_off_bullet_lists(paragraph) == [paragraph]


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- the bullet splitters downstream would cut at a glyph inside an item or a lead-in --
        (
            "Requirements:\n• Tighten the bolt to 10 N\u00b7m of torque\n",
            "Requirements: • Tighten the bolt to 10 N\u00b7m of torque ",
        ),
        (
            "Requirements:\n• This installation must always be *really* safe\n",
            "Requirements: • This installation must always be *really* safe ",
        ),
        (
            "Required *production* settings:\n• Install the latest Python version first and"
            " keep it updated\n",
            "Required *production* settings: • Install the latest Python version first and keep"
            " it updated ",
        ),
        (
            "Calculations:\n• Multiply the two numbers 3 \u00b7 4 to get twelve\n",
            "Calculations: • Multiply the two numbers 3 \u00b7 4 to get twelve ",
        ),
        (
            "Calculations:\n• Multiply the two numbers 3 \u2219 4 to get twelve\n",
            "Calculations: • Multiply the two numbers 3 \u2219 4 to get twelve ",
        ),
        # -- also when an earlier list in the paragraph would have been split off --
        (
            "Fruits:\n• apple\nVegetables:\n• carrots, about 2 \u00b7 3 kg of them from the"
            " farm market\n",
            "Fruits: • apple Vegetables: • carrots, about 2 \u00b7 3 kg of them from the farm"
            " market ",
        ),
    ],
)
def test_group_broken_paragraphs_keeps_a_lead_in_list_with_an_inline_bullet_glyph_as_before(
    text: str, expected: str, sep: str
):
    text = text.replace("\n", sep)

    assert core._split_off_bullet_lists(text) == [text]
    assert core.group_broken_paragraphs(text) == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- the bullet matcher downstream reads no bullet when another glyph follows it --
        (
            "Allowed temperature offsets for this process:\n•- 5 \u00b0C\n• 0 \u00b0C\n",
            "Allowed temperature offsets for this process: •- 5 \u00b0C • 0 \u00b0C ",
        ),
        (
            "Allowed temperature offsets for this process:\n•\u2013 5 \u00b0C\n• 0 \u00b0C\n",
            "Allowed temperature offsets for this process: •\u2013 5 \u00b0C • 0 \u00b0C ",
        ),
        # -- also when an earlier list in the paragraph would have been split off --
        (
            "Fruits:\n• apple\nAllowed temperature offsets for this process:\n•- 5 \u00b0C\n",
            "Fruits: • apple Allowed temperature offsets for this process: •- 5 \u00b0C ",
        ),
    ],
)
def test_group_broken_paragraphs_keeps_a_lead_in_list_with_a_glyph_after_its_bullet_as_before(
    text: str, expected: str, sep: str
):
    text = text.replace("\n", sep)

    assert core._split_off_bullet_lists(text) == [text]
    assert core.group_broken_paragraphs(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Document title\fDocument subtitle\n• check\n",
            "Document title\n\nDocument subtitle\n\n• check",
        ),
        ("Document title\fDocument subtitle\n", "Document title\n\nDocument subtitle"),
        # -- a custom line_split keeps its own split, inside a list too --
        ("Items:\n• first\f• second\n", "Items:\n\n• first\n\n• second"),
        (
            "Items:\n• first\fNotes after the list\n",
            "Items:\n\n• first\n\nNotes after the list",
        ),
    ],
)
def test_group_broken_paragraphs_splits_the_lines_around_a_list_with_a_custom_line_split(
    text: str, expected: str
):
    line_split = re.compile(r"\s*[\n\f]\s*")
    assert core.group_broken_paragraphs(text, line_split=line_split) == expected


def test_split_off_bullet_lists_keeps_a_long_wrapped_list_item_whole():
    continuation = "\n".join(f"and then wrapped line {i} of the item" for i in range(20000))
    text = f"Steps:\n• the first item starts here\n{continuation}\n• second"

    assert core._split_off_bullet_lists(text) == [text]


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "1. Send the signed contract back to the client\n2. Book the meeting room\n",
            ["1. Send the signed contract back to the client", "2. Book the meeting room"],
        ),
        (
            "1) Send the signed contract back to the client\n2) Book the meeting room\n",
            ["1) Send the signed contract back to the client", "2) Book the meeting room"],
        ),
        # -- a wrapped line stays with its item, also one that starts with a number or a sign --
        (
            "1. Send the signed contract\n   back to the client in\n   Berlin\n2. Install\n"
            "2019 edition of SQL Server\n3. Keep the temperature of the room below\n-5 degrees\n",
            [
                "1. Send the signed contract back to the client in Berlin",
                "2. Install 2019 edition of SQL Server",
                "3. Keep the temperature of the room below -5 degrees",
            ],
        ),
        # -- prose right after the list, with no blank line, looks like a wrapped line --
        (
            "1. Send the signed contract back to the client\n2. Book the meeting room\n"
            "Thank you for your help.\n\nSee you soon.",
            [
                "1. Send the signed contract back to the client",
                "2. Book the meeting room Thank you for your help.",
                "See you soon.",
            ],
        ),
        # -- an item can start with a quote or a bracket, or have no letters --
        (
            '1. "Seller" means the party that sells the goods\n2. (B) Buyer\n3. 2024\n',
            ['1. "Seller" means the party that sells the goods', "2. (B) Buyer", "3. 2024"],
        ),
        # -- Korean has no uppercase or lowercase, so "pip" later in the item says nothing --
        (
            "1. 먼저 Python 설치 파일을 내려받아 실행합니다\n2. 서버에서 pip 명령을 실행합니다\n",
            ["1. 먼저 Python 설치 파일을 내려받아 실행합니다", "2. 서버에서 pip 명령을 실행합니다"],
        ),
        # -- sub-items without a number stay with their item --
        (
            "1. Pack these things for the trip:\n   - a tent\n   a) with poles\n2. Leave early\n",
            ["1. Pack these things for the trip: - a tent a) with poles", "2. Leave early"],
        ),
        # -- a bullet glyph inside an item is kept and doesn't split it --
        (
            "1. Choose the colors of the new logo\n2. Red • blue\n3. Use 10 N\u00b7m\n"
            "4. Be *really* sure\n",
            [
                "1. Choose the colors of the new logo",
                "2. Red • blue",
                "3. Use 10 N\u00b7m",
                "4. Be *really* sure",
            ],
        ),
        # -- an indented list; the blank line before it is split off with the first indent --
        (
            "Steps:\n\n  1. Send the signed contract back to the client\n  2. Book the room\n",
            ["Steps:", "1. Send the signed contract back to the client", "2. Book the room"],
        ),
        # -- numbers past 9, aligned on the left and on the right --
        *(
            (
                "Steps:\n\n"
                + "".join(
                    f"{str(n) + '.':{align}3} Do step {n} of this long list\n" for n in range(1, 12)
                ),
                ["Steps:", *(f"{n}. Do step {n} of this long list" for n in range(1, 12))],
            )
            for align in ("<", ">")
        ),
        (
            "\n1. Send the signed contract back to the client\n2. Book the meeting room\n\nBye",
            ["1. Send the signed contract back to the client", "2. Book the meeting room", "Bye"],
        ),
    ],
)
def test_group_broken_paragraphs_splits_a_numbered_list_into_its_items(
    text: str, expected: list[str], sep: str
):
    grouped = core.group_broken_paragraphs(text.replace("\n", sep))

    assert [re.sub(" +", " ", part) for part in grouped.split("\n\n")] == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "lines",
    [
        # -- a sentence that wraps before a number --
        ["1. The two parties agree on the terms in Article", "2. of the contract."],
        ['1. "Seller" means the party named in Article', "2. of the contract."],
        ["1. The two parties agree on the terms in Article", "2. (b) of the contract."],
        ["1. The company was founded by two people in", "2024. The office is in Rome."],
        ["1. The price of the ticket went up to", "45. The old one was", "2. Nobody liked it."],
        ["1. The two parties agree on the terms in Article", "   2. The contract is long."],
        ["The two parties agree on the terms in Article", "2. The contract is long."],
        # -- numbers that are not 1, 2, 3 and so on --
        ["3. Send the signed contract back to the client", "4. Book the meeting room"],
        ["1. Send the signed contract back to the client", "3. Book the meeting room"],
        ["1. Send the signed contract back to the client", "1. Book the meeting room"],
        ["1.1 Send the signed contract back to the client", "1.2 Book the meeting room"],
        # -- a list inside a list, and two kinds of marks --
        ["1. Send the contract back", "   1. Sign it on every page", "   2. Scan it", "2. Rest"],
        ["1. Send the signed contract back to the client", "2) Book the meeting room"],
        ["1. Send the signed contract back to the client", "2) Book the room", "2. Rest"],
        ["1. Send the signed contract back to the client", "1) Sign it", "2) Scan it", "2. Rest"],
        # -- a list that doesn't start its paragraph --
        ["Please do these three things today:", "1. Send the contract", "2. Book the room"],
        ["> 1. Send the signed contract back to the client", "> 2. Book the meeting room"],
        ["1. Send the signed contract back to the client", "and book the meeting room"],
        # -- more digits than Python converts to an int --
        ["1. Send the signed contract back to the client", "2" * 5000 + ". Book the room"],
    ],
)
def test_group_broken_paragraphs_joins_lines_that_are_not_clearly_a_numbered_list(
    lines: list[str], sep: str
):
    text = "Intro\n\n" + "\n".join(lines) + "\n\nEnd"

    assert core.group_broken_paragraphs(text.replace("\n", sep)) == (
        "Intro\n\n" + " ".join(line.strip() for line in lines) + "\n\nEnd"
    )


def test_group_broken_paragraphs_joins_a_numbered_list_with_a_custom_line_split():
    text = "1. Send the signed contract back to the client\n2. Book the meeting room"

    assert core.group_broken_paragraphs(text, line_split=re.compile(r"\s*\n\s*")) == (
        "1. Send the signed contract back to the client 2. Book the meeting room"
    )


def test_group_bullet_paragraph_with_e_bullets():
    text = """e The big red fox
is walking down the lane.

e At the end of the lane
the fox met a friendly bear."""
    assert core.group_bullet_paragraph(text) == [
        "· The big red fox is walking down the lane. ",
        "· At the end of the lane the fox met a friendly bear.",
    ]


def test_group_bullet_paragraph_splits_dash_bullets_at_line_start():
    text = """- The big red fox
is walking down the lane.
- At the end of the lane
the fox met a friendly bear."""
    assert core.group_bullet_paragraph(text) == [
        "- The big red fox is walking down the lane. ",
        "- At the end of the lane the fox met a friendly bear.",
    ]


def test_group_bullet_paragraph_keeps_hyphens_inside_dash_bullet_items():
    """A hyphen inside a bullet item is punctuation, not a second bullet."""
    text = """- deploy my-service now
- check the state-of-the-art model
- call 555-123-4567"""
    assert core.group_bullet_paragraph(text) == [
        "- deploy my-service now ",
        "- check the state-of-the-art model ",
        "- call 555-123-4567",
    ]


@pytest.mark.parametrize(
    "separator",
    ["\x0c", "\x0b", "\x85", "\u2028", "\u2029", "\x1c"],
    ids=["form-feed", "vertical-tab", "nel", "line-sep", "para-sep", "file-sep"],
)
def test_group_bullet_paragraph_splits_bullets_behind_a_line_separator(separator: str):
    """A separator between the newline and the dash must not prevent the split.

    These characters sit where indentation would, so the indentation class has to consume
    them; refusing them leaves the `(?<=\\n)` lookbehind unable to reach the dash and both
    items collapse into one. They are whitespace, and the rejoin normalises whitespace
    away regardless, so consuming them loses nothing.
    """
    assert core.group_bullet_paragraph(f"- a here\n{separator}- b here") == [
        "- a here ",
        "- b here",
    ]


def test_group_bullet_paragraph_splits_indented_dash_bullets():
    text = """- top level item
  - nested my-service item"""
    assert core.group_bullet_paragraph(text) == [
        "- top level item ",
        "- nested my-service item",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- hyphenated values are single paragraphs, not one paragraph per fragment --
        ("Phone: 555-123-4567\n\nEnd", "Phone: 555-123-4567\n\nEnd"),
        ("SSN: 123-45-6789\n\nEnd", "SSN: 123-45-6789\n\nEnd"),
        ("Date: 2026-08-19\n\nEnd", "Date: 2026-08-19\n\nEnd"),
        ("Card: 4111-1111-1111-1111\n\nEnd", "Card: 4111-1111-1111-1111\n\nEnd"),
        ("IBAN: GB29-NWBK-6016-1331-9268-19\n\nEnd", "IBAN: GB29-NWBK-6016-1331-9268-19\n\nEnd"),
        (
            "trace_id: 550e8400-e29b-41d4-a716-446655440000\n\nEnd",
            "trace_id: 550e8400-e29b-41d4-a716-446655440000\n\nEnd",
        ),
        ("Contact: Jean-Luc Picard\n\nEnd", "Contact: Jean-Luc Picard\n\nEnd"),
        ("name: my-service\n\nEnd", "name: my-service\n\nEnd"),
        (
            "2026-08-19 ERROR conn-pool-3 failed\n\nEnd",
            "2026-08-19 ERROR conn-pool-3 failed\n\nEnd",
        ),
        # -- CJK never satisfies the space-separated `all_lines_short` guard --
        ("連絡先：090-1234-5678\n\n住所：東京", "連絡先：090-1234-5678\n\n住所：東京"),
        # -- en-dash is ambiguous in the same way --
        ("Range: 10–20\n\nEnd", "Range: 10–20\n\nEnd"),
        # -- unambiguous bullet glyphs still split inline (trailing space is pre-existing) --
        ("• milk • eggs • bread\n\nEnd", "• milk \n\n• eggs \n\n• bread\n\nEnd"),
        # -- dash bullets at line start still become separate paragraphs --
        (
            "- first item here\n- second item here\n\nEnd",
            "- first item here \n\n- second item here\n\nEnd",
        ),
        # -- NOTE: declared behavior change. Inline dash bullets on one line no longer
        # -- split; keeping hyphenated identifiers intact is worth this trade.
        ("- one - two - three\n\nEnd", "- one - two - three\n\nEnd"),
    ],
)
def test_group_broken_paragraphs_does_not_split_on_hyphens(text: str, expected: str):
    assert core.group_broken_paragraphs(text) == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SELECT * FROM users\n", "SELECT * FROM users"),
        # -- six words, but fewer than five on each side of the "*" --
        ("SELECT * FROM users WHERE id\n", "SELECT * FROM users WHERE id"),
        ("Torque\n\n10 N\u00b7m\n\nEnd", "Torque\n\n10 N\u00b7m\n\nEnd"),
        ("3 \u2219 4\n\nEnd", "3 \u2219 4\n\nEnd"),
        # -- no spaces between words, so a sentence of any length counts as short --
        (
            "卡尔\u00b7马克思于1818年出生在德国的特里尔城。\n\n完",
            "卡尔\u00b7马克思于1818年出生在德国的特里尔城。\n\n完",
        ),
        # -- several symbols in one line, at its end, and next to each other --
        ("a*b*c \u00b7 d\n", "a*b*c \u00b7 d"),
        ("Total *\nTax: 2\n", "Total *\n\nTax: 2"),
        ("x ** 2\n", "x ** 2"),
        # -- a form feed after the symbol ends its line, as it does on a page of plain text --
        ("Total *\fTax: 2\n", "Total *\n\n\fTax: 2"),
        # -- the lines around a symbol stay separate --
        ("Price: 5 * 3 = 15\nTax: 2\n", "Price: 5 * 3 = 15\n\nTax: 2"),
        # -- an unambiguous bullet still splits the line, and only there --
        ("List: • 2 * 3 • eggs\n", "List: \n\n•\n\n 2 * 3 \n\n•\n\n eggs"),
    ],
)
def test_group_broken_paragraphs_keeps_a_symbol_inside_a_short_line(
    text: str, expected: str, sep: str
):
    assert core.group_broken_paragraphs(text.replace("\n", sep)).rstrip() == expected


def _text_of_lines(text: str) -> list[str]:
    return [line.strip() for line in core.group_broken_paragraphs(text).split("\n\n")]


@pytest.mark.parametrize("glyph", ["*", "\u00b7", "\u2219"])
@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Steps:\n* first\n* second\n", ["Steps:", "*", "first", "*", "second"]),
        ("Steps:\n  * first\n\t* second\n", ["Steps:", "*", "first", "*", "second"]),
        ("Document title\f* first\n", ["Document title", "*", "first"]),
        # -- a line of symbols only, or one that starts with a run of them --
        ("Intro\n* * *\nMore text\n", ["Intro", "*", "*", "*", "More text"]),
        ("Intro\n***\nMore text\n", ["Intro\n**", "*", "More text"]),
        ("Intro\n** x\nMore\n", ["Intro\n*", "*", "x", "More"]),
        # -- after another bullet, a symbol starts the item --
        ("Intro\n- * first\n", ["Intro", "-", "*", "first"]),
        ("List: • * first\n", ["List:", "•", "*", "first"]),
        ("List: •* first\n", ["List: •", "*", "first"]),
        ("List: • milk • eggs\n", ["List:", "•", "milk", "•", "eggs"]),
    ],
)
def test_group_broken_paragraphs_still_splits_at_a_symbol_that_starts_a_line(
    text: str, expected: list[str], sep: str, glyph: str
):
    text = text.replace("*", glyph).replace("\n", sep)

    assert [line.replace(sep, "\n") for line in _text_of_lines(text)] == [
        line.replace("*", glyph) for line in expected
    ]


def test_group_broken_paragraphs_keeps_the_symbols_a_custom_line_split_cuts_at():
    line_split = re.compile(r"(\*|\s*\n\s*)")

    assert core.group_broken_paragraphs("w*h\nEnd\n", line_split=line_split) == (
        "w\n\n*\n\nh\n\nEnd"
    )


def test_group_broken_paragraphs_still_splits_short_unrelated_lines():
    """The Apache-License case the comment in `group_broken_paragraphs` cites."""
    text = """Apache License
Version 2.0, January 2004
http://www.apache.org/licenses/"""
    assert core.group_broken_paragraphs(text) == (
        "Apache License\n\nVersion 2.0, January 2004\n\nhttp://www.apache.org/licenses/"
    )


@pytest.mark.parametrize(
    # NOTE(yuming): Tests combined cleaners
    (
        "text",
        "extra_whitespace",
        "dashes",
        "bullets",
        "lowercase",
        "trailing_punctuation",
        "expected",
    ),
    [
        ("  Risk-factors ", True, True, False, False, False, "Risk factors"),
        ("● Point!  ●●● ", True, False, True, False, False, "Point! ●●●"),
        ("Risk- factors ", True, False, False, True, False, "risk- factors"),
        ("Risk   factors: ", True, False, False, False, True, "Risk factors"),
        ("● Risk-factors●●● ", False, True, True, False, False, "Risk factors●●●"),
        ("Risk-factors ", False, True, False, True, False, "risk factors"),
        ("Risk-factors: ", False, True, False, False, True, "Risk factors"),
        ("● Point! ●●● ", False, False, True, True, False, "point! ●●●"),
        ("● Point! ●●●: ", False, False, True, False, True, "Point! ●●●"),
        ("Risk factors: ", False, False, False, True, True, "risk factors"),
    ],
)
def test_clean(text, extra_whitespace, dashes, bullets, lowercase, trailing_punctuation, expected):
    assert (
        core.clean(
            text=text,
            extra_whitespace=extra_whitespace,
            dashes=dashes,
            bullets=bullets,
            trailing_punctuation=trailing_punctuation,
            lowercase=lowercase,
        )
        == expected
    )


def test_clean_extra_whitespace_with_index_run_treats_carriage_return_as_whitespace():
    text = "BOLD\rLINK  https://example.com"
    cleaned, moved_indices = core.clean_extra_whitespace_with_index_run(text)

    assert cleaned == "BOLD LINK https://example.com"
    assert core.index_adjustment_after_clean_extra_whitespace(
        text.index("https://example.com"), moved_indices
    ) == cleaned.index("https://example.com")


def test_clean_extra_whitespace_with_index_run_maps_offsets_across_crlf():
    # Collapses before and just after the target: the mapping must be read at the original
    # position, or the offset lands on the space before "GO".
    text = "a\r\nb\r\nc\r\nGO\r\nd"
    cleaned, moved_indices = core.clean_extra_whitespace_with_index_run(text)

    assert cleaned == "a b c GO d"
    assert core.index_adjustment_after_clean_extra_whitespace(
        text.index("GO"), moved_indices
    ) == cleaned.index("GO")


def test_bytes_string_to_string():
    text = "\xe6\xaf\x8f\xe6\x97\xa5\xe6\x96\xb0\xe9\x97\xbb"
    assert core.bytes_string_to_string(text, "utf-8") == "每日新闻"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # -- a "*" that opens emphasis is part of the text --
        ("*Note:* the store is closed", "*Note:* the store is closed"),
        ("*Agenda*", "*Agenda*"),
        # -- any other leading "*" is a bullet --
        ("* milk", "milk"),
        ("*milk", "milk"),
        ("*p = 2 * 3;", "p = 2 * 3;"),
        ("*.log and *.txt", ".log and *.txt"),
        ("*a*b", "a*b"),
    ],
)
def test_clean_bullets_keeps_the_asterisk_that_opens_emphasis(text: str, expected: str):
    assert core.clean_bullets(text) == expected


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("*Ravi* owns this and *Asha* owns that.", ["*Ravi* owns this and *Asha* owns that."]),
        ("*Name:* Ravi\n*City:* Pune", ["*Name:* Ravi", "*City:* Pune"]),
        # -- a heading stays apart from the text or the list below it --
        ("*Regards*\nJohn Smith", ["*Regards*", "John Smith"]),
        ("*Buy*\n* fresh whole milk\n* rye bread", ["*Buy*", "* fresh whole milk", "* rye bread"]),
        ("*Buy*\n- fresh whole milk\n- rye bread", ["*Buy*", "- fresh whole milk", "- rye bread"]),
        # -- a long line is wrapped, inside the emphasis or after it --
        ("*one two\nthree* four five\nsix", ["*one two three* four five six"]),
        # -- emphasis that starts a later line --
        ("Hi team,\n*Note:* read this", ["Hi team,", "*Note:* read this"]),
    ],
)
def test_group_broken_paragraphs_keeps_emphasis_at_the_start_of_a_line(
    text: str, expected: list[str], sep: str
):
    grouped = core.group_broken_paragraphs(text.replace("\n", sep))
    assert [p.strip() for p in grouped.split("\n\n")] == expected
