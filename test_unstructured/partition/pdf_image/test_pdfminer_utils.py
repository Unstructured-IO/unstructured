import io
from importlib import reload
from unittest.mock import MagicMock, patch

import pytest
from pdfminer.encodingdb import EncodingDB
from pdfminer.layout import (
    LTChar,
    LTComponent,
    LTContainer,
    LTFigure,
    LTLayoutContainer,
    LTPage,
    LTTextBox,
    LTTextLine,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import PDFStream
from pdfminer.psexceptions import PSSyntaxError
from pdfminer.psparser import LIT
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from test_unstructured.unit_utils import example_doc_path
from unstructured.partition.pdf import partition_pdf
from unstructured.partition.pdf_image.pdfminer_utils import (
    CustomPDFPageInterpreter,
    CustomPDFResourceManager,
    CustomPDFTrueTypeFont,
    CustomPDFType1Font,
    CustomPDFType3Font,
    PagesToSkip,
    _is_duplicate_char,
    deduplicate_chars_in_text_line,
    extract_text_objects,
    get_text_with_deduplication,
    open_pdfminer_pages_generator,
    overlaps_page,
)
from unstructured.partition.utils import config as partition_config


def _make_char():
    return LTChar(
        matrix=(1, 0, 0, 1, 0, 0),
        font=MagicMock(),
        fontsize=12,
        scaling=1,
        rise=0,
        text="x",
        textwidth=10,
        textdisp=(0, 1),
        ncs=MagicMock(),
        graphicstate=MagicMock(),
    )


def _make_interpreter(cur_item):
    interp = object.__new__(CustomPDFPageInterpreter)
    interp.device = MagicMock()
    interp.device.cur_item = cur_item
    interp.textstate = MagicMock()
    interp.graphicstate = MagicMock()
    return interp


def test_patch_render_mode_only_new_chars():
    """Only chars added after the snapshot index should be patched."""
    page = LTLayoutContainer(bbox=(0, 0, 100, 100))
    interp = _make_interpreter(page)

    old_char = _make_char()
    page.add(old_char)

    interp.textstate.render = 3
    interp._patch_current_chars_with_render_mode(start=1)

    assert not hasattr(old_char, "rendermode")


def test_patch_render_mode_correct_value():
    """Chars in the patched range should get the current render mode."""
    page = LTLayoutContainer(bbox=(0, 0, 100, 100))
    interp = _make_interpreter(page)

    char = _make_char()
    page.add(char)

    interp.textstate.render = 3
    interp._patch_current_chars_with_render_mode(start=0)

    assert char.rendermode == 3


def test_patch_render_mode_preserved_after_figure_with_text():
    """When cur_item reverts to the page after a figure that contained text ops,
    previously patched chars must keep their original render mode."""
    page = LTLayoutContainer(bbox=(0, 0, 100, 100))
    interp = _make_interpreter(page)

    # Text op on page with render_mode=0
    char_a = _make_char()
    page.add(char_a)
    interp.textstate.render = 0
    interp._patch_current_chars_with_render_mode(start=0)

    # begin_figure — cur_item switches to figure
    figure = LTFigure("test", (0, 0, 50, 50), (1, 0, 0, 1, 0, 0))
    interp.device.cur_item = figure

    # Text op inside figure
    fig_char = _make_char()
    figure.add(fig_char)
    interp._patch_current_chars_with_render_mode(start=0)

    # end_figure — cur_item reverts to page
    interp.device.cur_item = page

    # Render mode changes, new text op on page
    interp.textstate.render = 3
    char_b = _make_char()
    page.add(char_b)
    interp._patch_current_chars_with_render_mode(start=1)

    assert char_a.rendermode == 0
    assert char_b.rendermode == 3


def test_do_TJ_snapshots_before_super():
    """do_TJ should snapshot len(objs) before super() adds chars,
    so only the newly added chars are patched."""
    page = LTLayoutContainer(bbox=(0, 0, 100, 100))
    interp = _make_interpreter(page)

    old_char = _make_char()
    page.add(old_char)
    old_char.rendermode = 0

    new_char = _make_char()

    def fake_super_do_TJ(self, seq):
        page.add(new_char)

    interp.textstate.render = 3
    interp.textstate.font = MagicMock()
    with patch.object(CustomPDFPageInterpreter.__bases__[0], "do_TJ", fake_super_do_TJ):
        interp.do_TJ([b"test"])

    assert old_char.rendermode == 0
    assert new_char.rendermode == 3


def test_extract_text_objects_nested_containers():
    """Test extract_text_objects with nested LTContainers."""
    # Mock LTTextLine objects
    mock_text_line1 = MagicMock(spec=LTTextLine)
    mock_text_line2 = MagicMock(spec=LTTextLine)

    # Mock inner container containing one LTTextLine
    mock_inner_container = MagicMock(spec=LTContainer)
    mock_inner_container.__iter__.return_value = [mock_text_line2]

    # Mock outer container containing another LTTextLine and the inner container
    mock_outer_container = MagicMock(spec=LTContainer)
    mock_outer_container.__iter__.return_value = [mock_text_line1, mock_inner_container]

    # Call the function with the outer container
    result = extract_text_objects(mock_outer_container)

    # Assert both text line objects are extracted, even from nested containers
    assert len(result) == 2
    assert mock_text_line1 in result
    assert mock_text_line2 in result


# -- Tests for character deduplication (fake bold fix) --


def _create_mock_ltchar(
    text: str, x0: float, y0: float, width: float = 6.0, height: float = 2.0
) -> MagicMock:
    """Helper to create a mock LTChar with specified text and position.

    Includes x1, y1 so _is_duplicate_char overlap logic works (fake-bold detection
    uses bounding box overlap). Default width/height give overlap ratio > 0.5 for
    chars within threshold distance.
    """
    mock_char = MagicMock(spec=LTChar)
    mock_char.get_text.return_value = text
    mock_char.x0 = x0
    mock_char.y0 = y0
    mock_char.x1 = x0 + width
    mock_char.y1 = y0 + height
    return mock_char


class TestIsDuplicateChar:
    """Tests for _is_duplicate_char function."""

    def test_same_char_same_position_is_duplicate(self):
        """Two identical characters at the same position should be duplicates."""
        char1 = _create_mock_ltchar("A", 10.0, 20.0)
        char2 = _create_mock_ltchar("A", 10.0, 20.0)
        assert _is_duplicate_char(char1, char2, threshold=3.0) is True

    def test_same_char_close_position_is_duplicate(self):
        """Two identical characters at close positions should be duplicates."""
        char1 = _create_mock_ltchar("B", 10.0, 20.0)
        char2 = _create_mock_ltchar("B", 11.5, 21.0)  # Within 3.0 threshold
        assert _is_duplicate_char(char1, char2, threshold=3.0) is True

    def test_same_char_far_position_not_duplicate(self):
        """Two identical characters at far positions should not be duplicates."""
        char1 = _create_mock_ltchar("C", 10.0, 20.0)
        char2 = _create_mock_ltchar("C", 15.0, 20.0)  # 5.0 > 3.0 threshold
        assert _is_duplicate_char(char1, char2, threshold=3.0) is False

    def test_different_chars_same_position_not_duplicate(self):
        """Two different characters at the same position should not be duplicates."""
        char1 = _create_mock_ltchar("A", 10.0, 20.0)
        char2 = _create_mock_ltchar("B", 10.0, 20.0)
        assert _is_duplicate_char(char1, char2, threshold=3.0) is False

    def test_threshold_boundary(self):
        """Test behavior at exact threshold boundary."""
        char1 = _create_mock_ltchar("X", 10.0, 20.0)
        char2 = _create_mock_ltchar("X", 13.0, 20.0)  # Exactly at threshold
        # At threshold means NOT within threshold (uses < not <=)
        assert _is_duplicate_char(char1, char2, threshold=3.0) is False

        char3 = _create_mock_ltchar("X", 12.9, 20.0)  # Just under threshold
        assert _is_duplicate_char(char1, char3, threshold=3.0) is True


class TestDeduplicateCharsInTextLine:
    """Tests for deduplicate_chars_in_text_line function."""

    def test_no_duplicates_returns_original(self):
        """Text line without duplicates should return original text."""
        chars = [
            _create_mock_ltchar("H", 10.0, 20.0),
            _create_mock_ltchar("i", 15.0, 20.0),
        ]
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter(chars)
        mock_text_line.get_text.return_value = "Hi"

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=3.0)
        assert result == "Hi"

    def test_fake_bold_duplicates_removed(self):
        """Fake bold text (each char doubled) should be deduplicated."""
        # Simulates "BOLD" rendered as "BBOOLLDD" with duplicate positions
        chars = [
            _create_mock_ltchar("B", 10.0, 20.0),
            _create_mock_ltchar("B", 10.5, 20.0),  # Duplicate
            _create_mock_ltchar("O", 20.0, 20.0),
            _create_mock_ltchar("O", 20.5, 20.0),  # Duplicate
            _create_mock_ltchar("L", 30.0, 20.0),
            _create_mock_ltchar("L", 30.5, 20.0),  # Duplicate
            _create_mock_ltchar("D", 40.0, 20.0),
            _create_mock_ltchar("D", 40.5, 20.0),  # Duplicate
        ]
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter(chars)

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=3.0)
        assert result == "BOLD"

    def test_threshold_zero_disables_deduplication(self):
        """Setting threshold to 0 should disable deduplication."""
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.get_text.return_value = "BBOOLLDD"

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=0)
        assert result == "BBOOLLDD"

    def test_negative_threshold_disables_deduplication(self):
        """Setting negative threshold should disable deduplication."""
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.get_text.return_value = "BBOOLLDD"

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=-1.0)
        assert result == "BBOOLLDD"

    def test_empty_text_line(self):
        """Empty text line should return original text."""
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter([])
        mock_text_line.get_text.return_value = ""

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=3.0)
        assert result == ""

    def test_legitimate_repeated_chars_preserved(self):
        """Legitimate repeated characters (different positions) should be preserved."""
        # "AA" where both A's are at different positions
        chars = [
            _create_mock_ltchar("A", 10.0, 20.0),
            _create_mock_ltchar("A", 20.0, 20.0),  # Different position, not duplicate
        ]
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter(chars)

        result = deduplicate_chars_in_text_line(mock_text_line, threshold=3.0)
        assert result == "AA"


class TestGetTextWithDeduplication:
    """Tests for get_text_with_deduplication function."""

    def test_with_text_line(self):
        """Should properly deduplicate text from LTTextLine."""
        chars = [
            _create_mock_ltchar("H", 10.0, 20.0),
            _create_mock_ltchar("H", 10.5, 20.0),  # Duplicate
            _create_mock_ltchar("i", 20.0, 20.0),
        ]
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter(chars)

        result = get_text_with_deduplication(mock_text_line, threshold=3.0)
        assert result == "Hi"

    def test_with_container(self):
        """Should handle LTContainer with nested LTTextLine."""
        chars = [
            _create_mock_ltchar("T", 10.0, 20.0),
            _create_mock_ltchar("T", 10.5, 20.0),  # Duplicate
        ]
        mock_text_line = MagicMock(spec=LTTextLine)
        mock_text_line.__iter__ = lambda self: iter(chars)

        mock_container = MagicMock(spec=LTContainer)
        mock_container.__iter__ = lambda self: iter([mock_text_line])

        result = get_text_with_deduplication(mock_container, threshold=3.0)
        assert result == "T"

    def test_with_generic_object(self):
        """Should fall back to get_text() for non-standard objects."""
        mock_obj = MagicMock()
        mock_obj.get_text.return_value = "fallback text"

        result = get_text_with_deduplication(mock_obj, threshold=3.0)
        assert result == "fallback text"

    def test_without_get_text(self):
        """Should return empty string for objects without get_text."""
        mock_obj = MagicMock(spec=[])  # No get_text method

        result = get_text_with_deduplication(mock_obj, threshold=3.0)
        assert result == ""


# -- Integration tests for fake-bold PDF deduplication --


class TestFakeBoldPdfIntegration:
    """Integration tests for fake-bold PDF deduplication using real PDF files.

    The test PDF (fake-bold-sample.pdf) contains text rendered with the "fake bold"
    technique where each character is drawn twice at slightly offset positions.
    This causes text extraction to show doubled characters (e.g., "BBOOLLDD" instead
    of "BOLD") unless deduplication is applied.
    """

    def test_fake_bold_pdf_without_deduplication_shows_doubled_chars(self, monkeypatch):
        """Test that extraction WITHOUT deduplication shows doubled characters.

        When PDF_CHAR_DUPLICATE_THRESHOLD is set to 0, deduplication is disabled
        and the raw text shows the fake-bold doubled characters.
        """
        monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "0")
        reload(partition_config)

        filename = example_doc_path("pdf/fake-bold-sample.pdf")
        elements = partition_pdf(filename=filename, strategy="fast")
        extracted_text = " ".join([el.text for el in elements])

        # Without deduplication, fake-bold text appears with doubled characters
        assert "BBOOLLDD" in extracted_text, (
            "Without deduplication, fake-bold text should show doubled characters "
            "like 'BBOOLLDD' instead of 'BOLD'"
        )

    def test_fake_bold_pdf_with_deduplication_shows_clean_text(self, monkeypatch):
        """Test that extraction WITH deduplication shows clean text.

        When PDF_CHAR_DUPLICATE_THRESHOLD is set to default (2.0), deduplication
        removes the duplicate characters and produces clean, readable text.
        """
        monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "2.0")
        reload(partition_config)

        filename = example_doc_path("pdf/fake-bold-sample.pdf")
        elements = partition_pdf(filename=filename, strategy="fast")
        extracted_text = " ".join([el.text for el in elements])

        # With deduplication, fake-bold text should be clean (no doubled chars)
        assert "BOLD" in extracted_text, (
            "With deduplication, text should contain clean 'BOLD' not 'BBOOLLDD'"
        )
        # Verify the doubled pattern is NOT present in the deduplicated fake-bold section
        # Note: The PDF contains 'BBOOLLDD' as explanatory text, so we check for
        # the specific pattern that would appear if deduplication failed on the
        # fake-bold rendered text (e.g., "TTEEXXTT" from "TEXT")
        assert "TTEEXXTT" not in extracted_text, (
            "With deduplication, fake-bold 'TEXT' should not appear as 'TTEEXXTT'"
        )

    def test_fake_bold_deduplication_reduces_text_length(self, monkeypatch):
        """Test that deduplication reduces text length for fake-bold PDFs.

        Compares extraction with and without deduplication to verify that
        the deduplicated text is shorter due to removal of duplicate characters.
        """
        filename = example_doc_path("pdf/fake-bold-sample.pdf")

        # Extract WITHOUT deduplication (threshold=0)
        monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "0")
        reload(partition_config)
        elements_no_dedup = partition_pdf(filename=filename, strategy="fast")
        text_no_dedup = " ".join([el.text for el in elements_no_dedup])

        # Extract WITH deduplication (threshold=2.0)
        monkeypatch.setenv("PDF_CHAR_DUPLICATE_THRESHOLD", "2.0")
        reload(partition_config)
        elements_with_dedup = partition_pdf(filename=filename, strategy="fast")
        text_with_dedup = " ".join([el.text for el in elements_with_dedup])

        # Deduplicated text should be shorter than non-deduplicated text
        assert len(text_with_dedup) < len(text_no_dedup), (
            f"Deduplicated text ({len(text_with_dedup)} chars) should be shorter "
            f"than non-deduplicated text ({len(text_no_dedup)} chars)"
        )


# -- Tests for embedded CMap stream parsing --


class TestParseEmbeddedCmapStream:
    """Unit tests for _parse_embedded_cmap_stream.

    pdfminer.six does not parse embedded Encoding CMap streams for CIDFonts.
    _parse_embedded_cmap_stream is our workaround that extracts code-to-CID
    mappings and writing mode from the raw CMap stream bytes.
    """

    @staticmethod
    def _parse(data: bytes):
        from unstructured.partition.pdf_image.pdfminer_utils import _parse_embedded_cmap_stream

        return _parse_embedded_cmap_stream(data)

    def test_vertical_wmode_is_preserved(self):
        """Embedded CMaps with WMode=1 (vertical) should produce a vertical CMap."""
        data = b"""
/WMode 1
1 begincodespacerange
<00> <0A>
endcodespacerange
1 begincidrange
<00> <0A> 0
endcidrange
"""
        cmap = self._parse(data)
        assert cmap.is_vertical() is True
        assert len(cmap.code2cid) == 11

    def test_horizontal_wmode_is_default(self):
        """CMaps without WMode or with WMode=0 should produce a horizontal CMap."""
        data = b"""
1 begincodespacerange
<00> <05>
endcodespacerange
1 begincidrange
<00> <05> 0
endcidrange
"""
        cmap = self._parse(data)
        assert cmap.is_vertical() is False

    def test_oversized_stream_returns_empty_cmap(self):
        """Streams exceeding the size cap should be rejected before any parsing."""
        from unstructured.partition.pdf_image.pdfminer_utils import _MAX_CMAP_STREAM_BYTES

        data = b"x" * (_MAX_CMAP_STREAM_BYTES + 1)
        cmap = self._parse(data)
        assert not cmap.code2cid

    def test_reversed_range_is_skipped(self):
        """A begincidrange where end < start should be silently skipped."""
        data = b"""
1 begincodespacerange
<00> <FF>
endcodespacerange
1 begincidrange
<80> <10> 0
endcidrange
"""
        cmap = self._parse(data)
        assert not cmap.code2cid

    def test_mapping_cap_bounds_total_entries(self):
        """The total mapping count should be bounded across both cidrange and cidchar."""
        from unittest.mock import patch

        data = b"""
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
1 begincidrange
<0000> <FFFF> 0
endcidrange
"""
        # Use a small cap to verify bounding without allocating huge dicts
        with patch("unstructured.partition.pdf_image.pdfminer_utils._MAX_CODE2CID_MAPPINGS", 100):
            cmap = self._parse(data)
            assert not cmap.code2cid  # 65536 > 100: entire CMap discarded, not partial

    def test_mapping_budget_second_range_discards_entire_cmap(self):
        """If a later cidrange would exceed the cap, reject the whole map (no holes)."""
        from unittest.mock import patch

        data = b"""
1 begincodespacerange
<00> <19>
endcodespacerange
2 begincidrange
<00> <09> 0
<0A> <19> 10
endcidrange
"""
        with patch("unstructured.partition.pdf_image.pdfminer_utils._MAX_CODE2CID_MAPPINGS", 15):
            cmap = self._parse(data)
            assert not cmap.code2cid


class TestBoundedStreamDecode:
    """Tests for _decode_pdfstream_with_limit.

    Verifies that oversized embedded CMap streams are rejected *before* full
    materialization, and that the shared PDFStream object is never mutated.
    """

    def test_oversized_flate_stream_rejected_before_materialization(self):
        """A small compressed payload that expands past the limit should be rejected
        without fully materializing the output, and the stream should not be mutated."""
        import zlib

        from pdfminer.psparser import LIT

        from unstructured.partition.pdf_image.pdfminer_utils import (
            _decode_pdfstream_with_limit,
        )

        payload = zlib.compress(b"x" * 200)
        stream = PDFStream({"Filter": LIT("FlateDecode")}, payload)

        result = _decode_pdfstream_with_limit(stream, max_decoded_bytes=100)
        assert result is None
        # Stream object must not be mutated
        assert stream.get_rawdata() is not None
        assert stream.data is None

    def test_normal_stream_decodes_within_limit(self):
        """A stream that fits within the limit should decode successfully."""
        import zlib

        from pdfminer.psparser import LIT

        from unstructured.partition.pdf_image.pdfminer_utils import (
            _decode_pdfstream_with_limit,
        )

        content = b"begincidrange <00> <05> 0 endcidrange"
        payload = zlib.compress(content)
        stream = PDFStream({"Filter": LIT("FlateDecode")}, payload)

        result = _decode_pdfstream_with_limit(stream, max_decoded_bytes=1000)
        assert result == content

    def test_encrypted_stream_without_objid_returns_none(self):
        """Decipher requires objid/genno; missing values skip decode (no crash)."""
        from unstructured.partition.pdf_image.pdfminer_utils import (
            _decode_pdfstream_with_limit,
        )

        stream = PDFStream({}, b"encrypted-bytes", decipher=lambda *a: b"x")
        stream.objid = None
        stream.genno = 0
        assert _decode_pdfstream_with_limit(stream, max_decoded_bytes=1000) is None

        stream.objid = 1
        stream.genno = None
        assert _decode_pdfstream_with_limit(stream, max_decoded_bytes=1000) is None

    def test_uncompressed_stream_returns_raw(self):
        """A stream with no filters should return the raw data directly."""
        from unstructured.partition.pdf_image.pdfminer_utils import (
            _decode_pdfstream_with_limit,
        )

        content = b"begincidrange <00> <05> 0 endcidrange"
        stream = PDFStream({}, content)

        result = _decode_pdfstream_with_limit(stream, max_decoded_bytes=1000)
        assert result == content


class TestCustomPDFCIDFont:
    """Tests for CustomPDFCIDFont constructor-time CMap resolution."""

    def test_vertical_wmode_sets_font_vertical_flag(self):
        """A vertical embedded CMap (WMode=1) should set font.vertical=True and
        font.default_disp != 0 at construction time, not just on the CMap."""
        import zlib

        from pdfminer.pdfinterp import PDFResourceManager
        from pdfminer.psparser import LIT

        from unstructured.partition.pdf_image.pdfminer_utils import CustomPDFCIDFont

        cmap_data = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> def
/CMapName /Test-Vertical-H def
/CMapType 1 def
/WMode 1 def
1 begincodespacerange
<00> <0A>
endcodespacerange
1 begincidrange
<00> <0A> 0
endcidrange
endcmap
end
end"""

        encoding_stream = PDFStream(
            {
                "Type": LIT("CMap"),
                "CMapName": LIT("Test-Vertical-H"),
                "CIDSystemInfo": {
                    "Registry": b"Adobe",
                    "Ordering": b"Identity",
                    "Supplement": 0,
                },
                "Filter": LIT("FlateDecode"),
            },
            zlib.compress(cmap_data),
        )

        tounicode_data = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<00> <FF>
endcodespacerange
1 beginbfrange
<00> <0A> <0041>
endbfrange
endcmap
end
end"""
        tounicode_stream = PDFStream({}, tounicode_data)

        spec = {
            "Type": LIT("Font"),
            "Subtype": LIT("CIDFontType2"),
            "BaseFont": LIT("TestSans"),
            "CIDSystemInfo": {
                "Registry": b"Adobe",
                "Ordering": b"Identity",
                "Supplement": 0,
            },
            "FontDescriptor": {
                "Type": LIT("FontDescriptor"),
                "FontName": LIT("TestSans"),
                "Flags": 32,
                "FontBBox": [0, -200, 1000, 800],
                "ItalicAngle": 0,
                "Ascent": 800,
                "Descent": -200,
                "CapHeight": 700,
                "StemV": 80,
            },
            "DW": 500,
            "Encoding": encoding_stream,
            "ToUnicode": tounicode_stream,
        }

        rsrcmgr = PDFResourceManager()
        font = CustomPDFCIDFont(rsrcmgr, spec, strict=False)

        assert font.cmap.is_vertical() is True
        assert font.vertical is True
        assert font.default_disp != 0


class TestCustomPDFResourceManager:
    """Tests for CustomPDFResourceManager font construction routing."""

    def test_returns_custom_cidfont_for_cid_subtypes(self):
        """CIDFontType2 fonts should be constructed as CustomPDFCIDFont."""
        from pdfminer.psparser import LIT

        from unstructured.partition.pdf_image.pdfminer_utils import (
            CustomPDFCIDFont,
            CustomPDFResourceManager,
        )

        cmap_data = b"""begincmap
1 begincodespacerange <00> <05> endcodespacerange
1 begincidrange <00> <05> 0 endcidrange
endcmap"""

        spec = {
            "Type": LIT("Font"),
            "Subtype": LIT("CIDFontType2"),
            "BaseFont": LIT("TestSans"),
            "CIDSystemInfo": {
                "Registry": b"Adobe",
                "Ordering": b"Identity",
                "Supplement": 0,
            },
            "FontDescriptor": {
                "Type": LIT("FontDescriptor"),
                "FontName": LIT("TestSans"),
                "Flags": 32,
                "FontBBox": [0, -200, 1000, 800],
                "ItalicAngle": 0,
                "Ascent": 800,
                "Descent": -200,
                "CapHeight": 700,
                "StemV": 80,
            },
            "DW": 500,
            "Encoding": PDFStream(
                {
                    "Type": LIT("CMap"),
                    "CMapName": LIT("Test-Custom-H"),
                    "CIDSystemInfo": {
                        "Registry": b"Adobe",
                        "Ordering": b"Identity",
                        "Supplement": 0,
                    },
                },
                cmap_data,
            ),
        }

        rsrcmgr = CustomPDFResourceManager()
        font = rsrcmgr.get_font(1, spec)

        assert isinstance(font, CustomPDFCIDFont)

    def test_caches_font_on_repeated_calls(self):
        """Repeated get_font calls with the same objid should return the cached instance."""
        from pdfminer.psparser import LIT

        from unstructured.partition.pdf_image.pdfminer_utils import (
            CustomPDFResourceManager,
        )

        cmap_data = b"""begincmap
1 begincodespacerange <00> <05> endcodespacerange
1 begincidrange <00> <05> 0 endcidrange
endcmap"""

        spec = {
            "Type": LIT("Font"),
            "Subtype": LIT("CIDFontType2"),
            "BaseFont": LIT("TestSans"),
            "CIDSystemInfo": {
                "Registry": b"Adobe",
                "Ordering": b"Identity",
                "Supplement": 0,
            },
            "FontDescriptor": {
                "Type": LIT("FontDescriptor"),
                "FontName": LIT("TestSans"),
                "Flags": 32,
                "FontBBox": [0, -200, 1000, 800],
                "ItalicAngle": 0,
                "Ascent": 800,
                "Descent": -200,
                "CapHeight": 700,
                "StemV": 80,
            },
            "DW": 500,
            "Encoding": PDFStream(
                {
                    "Type": LIT("CMap"),
                    "CMapName": LIT("Test-Custom-H"),
                    "CIDSystemInfo": {
                        "Registry": b"Adobe",
                        "Ordering": b"Identity",
                        "Supplement": 0,
                    },
                },
                cmap_data,
            ),
        }

        rsrcmgr = CustomPDFResourceManager()
        font1 = rsrcmgr.get_font(42, spec)
        font2 = rsrcmgr.get_font(42, spec)

        assert font1 is font2


def _tounicode_stream(mappings: dict[int, int]) -> PDFStream:
    bfchar = b"".join(b"<%02X> <%04X>\n" % (code, unicode) for code, unicode in mappings.items())
    return PDFStream(
        {},
        b"begincmap\n1 begincodespacerange <00> <FF> endcodespacerange\n"
        + b"%d beginbfchar\n" % len(mappings)
        + bfchar
        + b"endbfchar\nendcmap",
    )


def _simple_font(
    tounicode: dict[int, int],
    encoding: object = None,
    subtype: str = "Type1",
    **extra_spec: object,
):
    spec: dict[str, object] = {
        "Type": LIT("Font"),
        "Subtype": LIT(subtype),
        "BaseFont": LIT("Helvetica"),
        "ToUnicode": _tounicode_stream(tounicode),
        **extra_spec,
    }
    if encoding is not None:
        spec["Encoding"] = encoding
    return CustomPDFResourceManager().get_font(None, spec)


def _differences(*items: object, base_encoding: str | None = "WinAnsiEncoding") -> dict:
    encoding: dict[str, object] = {
        "Type": LIT("Encoding"),
        "Differences": [item if isinstance(item, int) else LIT(item) for item in items],
    }
    if base_encoding is not None:
        encoding["BaseEncoding"] = LIT(base_encoding)
    return encoding


def _type1_font_program(*assignments: tuple[int, str]) -> bytes:
    """The clear-text header of a Type 1 font program that makes `assignments` in order."""
    return (
        b"/Encoding 256 array\n0 1 255 {1 index exch /.notdef put} for\n"
        + b"".join(b"dup %d /%s put\n" % (code, name.encode()) for code, name in assignments)
        + b"readonly def\n"
    )


class TestSimpleFontNulRecovery:
    """Simple fonts whose ToUnicode CMap maps a character code to U+0000."""

    @pytest.mark.parametrize(
        ("glyph_name", "expected"),
        [
            ("fi", "\ufb01"),
            ("ff", "\ufb00"),
            ("ffi", "\ufb03"),
            ("uni0000", "\x00"),
            ("g123", "\x00"),
            (".notdef", "\x00"),
        ],
    )
    def test_uses_the_character_of_the_differences_glyph_name(self, glyph_name, expected):
        font = _simple_font({0x41: 0x0000}, _differences(0x41, glyph_name))

        assert font.to_unichr(0x41) == expected

    @pytest.mark.parametrize("glyph_name", ["g123", ".notdef"])
    def test_unresolved_glyph_name_does_not_fall_back_to_the_base_encoding(self, glyph_name):
        font = _simple_font({0x41: 0x0000}, _differences(0x41, glyph_name))

        # -- pdfminer.six keeps the base encoding's "A" for a glyph name it cannot resolve --
        assert font.cid2unicode[0x41] == "A"
        assert font.to_unichr(0x41) == "\x00"

    def test_differences_continue_from_the_last_code(self):
        font = _simple_font(
            {0x41: 0x0000, 0x42: 0x0000, 0x43: 0x0000},
            _differences(0x41, "fi", "g123", "ffi"),
        )

        assert [font.to_unichr(code) for code in (0x41, 0x42, 0x43)] == ["\ufb01", "\x00", "\ufb03"]

    def test_keeps_non_nul_tounicode_mappings(self):
        font = _simple_font({0x41: 0x0042}, _differences(0x41, "fi"))

        assert font.to_unichr(0x41) == "B"
        assert font.to_unichr(0x43) == "C"

    def test_uses_an_explicitly_named_encoding(self):
        font = _simple_font({0x41: 0x0000}, LIT("WinAnsiEncoding"))

        assert font.to_unichr(0x41) == "A"

    def test_uses_an_explicit_base_encoding_under_differences(self):
        font = _simple_font({0x41: 0x0000}, _differences(0x42, "fi"))

        assert font.to_unichr(0x41) == "A"

    @pytest.mark.parametrize("subtype", ["Type1", "TrueType"])
    @pytest.mark.parametrize(
        ("base_font", "flags"), [("ABCDEF+Dingbats", 4), ("Symbol", None), ("ZapfDingbats", None)]
    )
    @pytest.mark.parametrize(
        ("encoding", "expected"),
        [
            (LIT("WinAnsiEncoding"), "\x00"),
            (_differences(0x42, "fi"), "\x00"),
            (_differences(0x41, "fi"), "\ufb01"),
        ],
    )
    def test_uses_only_differences_of_a_symbolic_font(
        self, encoding, expected, base_font, flags, subtype
    ):
        # -- the font draws a symbol for 0x41, not the "A" of the predefined encoding --
        descriptor = {} if flags is None else {"FontDescriptor": {"Flags": flags}}
        font = _simple_font(
            {0x41: 0x0000}, encoding, subtype=subtype, BaseFont=LIT(base_font), **descriptor
        )

        assert font.to_unichr(0x41) == expected

    def test_keeps_nul_when_the_encoding_is_implicit(self):
        font = _simple_font({0x41: 0x0000})

        assert font.to_unichr(0x41) == "\x00"

    def test_keeps_nul_for_an_implicit_base_encoding_under_differences(self):
        font = _simple_font(
            {0x41: 0x0000, 0x42: 0x0000}, _differences(0x42, "fi", base_encoding=None)
        )

        assert font.to_unichr(0x41) == "\x00"
        assert font.to_unichr(0x42) == "\ufb01"

    def test_keeps_nul_for_an_unknown_encoding_name(self):
        font = _simple_font({0x41: 0x0000}, LIT("NoSuchEncoding"))

        assert font.to_unichr(0x41) == "\x00"

    @pytest.mark.parametrize(
        ("glyph_names", "expected"),
        [
            (["fi"], "\ufb01"),
            (["g123"], "\x00"),
            # -- the last name assigned to a code is the glyph that is drawn --
            (["fi", "g123"], "\x00"),
            (["fi", ".notdef"], "\x00"),
            (["fi", "uni0000"], "\x00"),
            (["g123", "fi"], "\ufb01"),
            (["fi", "g123", "ffi"], "\ufb03"),
        ],
    )
    def test_uses_the_encoding_of_an_embedded_type1_font_program(self, glyph_names, expected):
        header = _type1_font_program(*((0x41, name) for name in glyph_names), (0x42, "ff"))
        descriptor = {
            "Type": LIT("FontDescriptor"),
            "FontName": LIT("EmbeddedType1"),
            "Flags": 32,
            "FontBBox": [0, -200, 1000, 800],
            "FontFile": PDFStream({"Length1": len(header)}, header),
        }
        font = _simple_font(
            {0x41: 0x0000, 0x42: 0x0000},
            BaseFont=LIT("EmbeddedType1"),
            FontDescriptor=descriptor,
        )

        assert font.to_unichr(0x41) == expected
        assert font.to_unichr(0x42) == "\ufb00"

    @pytest.mark.parametrize(
        ("subtype", "font_class", "extra_spec"),
        [
            ("Type1", CustomPDFType1Font, {}),
            ("MMType1", CustomPDFType1Font, {}),
            ("TrueType", CustomPDFTrueTypeFont, {}),
            (
                "Type3",
                CustomPDFType3Font,
                {"FontBBox": [0, 0, 1000, 1000], "FontMatrix": [0.001, 0, 0, 0.001, 0, 0]},
            ),
        ],
    )
    def test_applies_to_every_simple_font_subtype(self, subtype, font_class, extra_spec):
        font = _simple_font(
            {0x41: 0x0000, 0x42: 0x0000},
            _differences(0x41, "ffi", ".notdef"),
            subtype=subtype,
            **extra_spec,
        )

        assert type(font) is font_class
        assert font.to_unichr(0x41) == "\ufb03"
        assert font.to_unichr(0x42) == "\x00"

    def test_leaves_the_shared_encoding_tables_unchanged(self):
        before = {name: dict(table) for name, table in EncodingDB.encodings.items()}

        _simple_font({0x41: 0x0000}, _differences(0x41, "g123", "fi"))
        _simple_font({0x41: 0x0000}, LIT("WinAnsiEncoding"))

        assert EncodingDB.encodings == before


def _pdf_with_glyph_mapped_to_nul(glyph_names: list[str], embedded: bool = False) -> bytes:
    """One page of text, "eAcient", whose font names code 0x41 each of `glyph_names` in turn
    and whose ToUnicode CMap maps 0x41 to U+0000.

    The names come from `/Differences` on top of WinAnsiEncoding or, when `embedded` is True,
    from an embedded Type 1 font program that is the font's only encoding."""
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=100)

    tounicode = DecodedStreamObject()
    tounicode.set_data(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfchar <41> <0000> endbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/EmbeddedType1" if embedded else "/Helvetica"),
            NameObject("/ToUnicode"): writer._add_object(tounicode),
        }
    )
    if embedded:
        header = _type1_font_program(
            *((ord(char), char) for char in "ecint"), *((0x41, name) for name in glyph_names)
        )
        font_file = DecodedStreamObject()
        font_file.set_data(header)
        font_file[NameObject("/Length1")] = NumberObject(len(header))
        font[NameObject("/FirstChar")] = NumberObject(0)
        font[NameObject("/Widths")] = ArrayObject([NumberObject(600)] * 256)
        font[NameObject("/FontDescriptor")] = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/FontDescriptor"),
                NameObject("/FontName"): NameObject("/EmbeddedType1"),
                NameObject("/Flags"): NumberObject(32),
                NameObject("/FontBBox"): ArrayObject(map(NumberObject, (0, -200, 1000, 800))),
                NameObject("/FontFile"): writer._add_object(font_file),
            }
        )
    else:
        differences = ArrayObject()
        for name in glyph_names:
            differences += [NumberObject(0x41), NameObject(f"/{name}")]
        font[NameObject("/Encoding")] = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Encoding"),
                NameObject("/BaseEncoding"): NameObject("/WinAnsiEncoding"),
                NameObject("/Differences"): differences,
            }
        )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 24 Tf 20 40 Td (eAcient) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)

    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _extracted_text(pdf_bytes: bytes) -> str:
    _, page_layout = next(open_pdfminer_pages_generator(io.BytesIO(pdf_bytes)))
    return "".join(obj.get_text() for obj in page_layout if isinstance(obj, LTTextBox)).strip()


@pytest.mark.parametrize(
    ("glyph_name", "expected_text"),
    [
        ("fi", "e\ufb01cient"),
        ("ff", "e\ufb00cient"),
        ("ffi", "e\ufb03cient"),
        ("g123", "e\x00cient"),
        (".notdef", "e\x00cient"),
    ],
)
def test_open_pdfminer_pages_generator_with_glyph_mapped_to_nul(glyph_name, expected_text):
    assert _extracted_text(_pdf_with_glyph_mapped_to_nul([glyph_name])) == expected_text


@pytest.mark.parametrize(
    ("glyph_names", "expected_text"),
    [
        (["fi", "g123"], "e\x00cient"),
        (["fi", ".notdef"], "e\x00cient"),
        (["fi", "uni0000"], "e\x00cient"),
        (["g123", "fi"], "e\ufb01cient"),
    ],
)
def test_open_pdfminer_pages_generator_with_embedded_font_code_named_twice(
    glyph_names, expected_text
):
    pdf_bytes = _pdf_with_glyph_mapped_to_nul(glyph_names, embedded=True)

    assert _extracted_text(pdf_bytes) == expected_text


@pytest.mark.parametrize(
    ("bbox", "expected"),
    [
        ((72, 700, 300, 712), True),  # inside the page
        ((0, 0, 612, 792), True),  # exactly the page box
        ((72, -4, 300, 8), True),  # straddles the bottom edge
        ((600, 700, 700, 712), True),  # straddles the right edge
        ((72, -212, 300, -200), False),  # below the page
        ((72, 1000, 300, 1012), False),  # above the page
        ((-300, 700, -72, 712), False),  # left of the page
        ((700, 700, 900, 712), False),  # right of the page
        ((72, 792, 300, 804), False),  # touches the top edge from outside
        ((-10, -10, 0, 0), False),  # touches a corner from outside
    ],
)
def test_overlaps_page(bbox, expected):
    page_layout = LTPage(1, (0, 0, 612, 792))
    assert overlaps_page(LTComponent(bbox), page_layout) is expected


@pytest.mark.parametrize(
    ("child_bboxes", "expected"),
    [
        ([(20, 20, 80, 32)], True),  # content on the page, although the figure box is not
        ([(-300, 20, -200, 32), (20, 20, 80, 32)], True),  # some content on the page
        ([(-300, 20, -200, 32)], False),  # all content off the page
        ([], False),  # nothing to show
    ],
)
def test_overlaps_page_decides_figures_by_their_contents(child_bboxes, expected):
    page_layout = LTPage(1, (0, 0, 612, 792))
    # -- pdfminer reads this form /BBox as x=-100, y=0, width=100, height=100 --
    figure = LTFigure("Fm1", (-100, 0, 100, 100), (1, 0, 0, 1, 0, 0))
    assert figure.bbox == (-100, 0, 0, 100)
    for bbox in child_bboxes:
        figure.add(LTComponent(bbox))

    assert overlaps_page(figure, page_layout) is expected


def test_overlaps_page_decides_nested_figures_by_their_contents():
    page_layout = LTPage(1, (0, 0, 612, 792))
    outer = LTFigure("Outer", (-200, 0, 100, 100), (1, 0, 0, 1, 0, 0))
    inner = LTFigure("Inner", (-100, 0, 100, 100), (1, 0, 0, 1, 0, 0))
    inner.add(LTComponent((20, 20, 80, 32)))
    outer.add(inner)

    assert overlaps_page(outer, page_layout) is True


def _pdf_with_one_font_per_page(rotations):
    """A PDF whose pages differ in size and rotation. Each has its own font with a ToUnicode stream.

    Returns the file, the object number of each page, and the object numbers of the streams each
    page refers to.
    """
    writer = PdfWriter()
    streams_by_page = []
    for i, rotation in enumerate(rotations):
        page = writer.add_blank_page(width=300 + 10 * i, height=500)
        to_unicode, contents = DecodedStreamObject(), DecodedStreamObject()
        to_unicode.set_data(b"1 beginbfchar <41> <0041> endbfchar")
        contents.set_data(b"BT /F1 12 Tf 72 300 Td (Page %d) Tj ET" % i)
        to_unicode_ref, contents_ref = writer._add_object(to_unicode), writer._add_object(contents)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/ToUnicode"): to_unicode_ref,
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        page[NameObject("/Contents")] = contents_ref
        page[NameObject("/Rotate")] = NumberObject(rotation)
        streams_by_page.append({to_unicode_ref.idnum, contents_ref.idnum})
    buffer = io.BytesIO()
    writer.write(buffer)
    page_object_numbers = tuple(page.indirect_reference.idnum for page in writer.pages)
    return buffer, page_object_numbers, streams_by_page


@pytest.mark.parametrize("skipped", [0, 1, 2, 3])
def test_open_pdfminer_pages_generator_keeps_the_geometry_and_position_of_a_skipped_page(skipped):
    file, page_object_numbers, _ = _pdf_with_one_font_per_page(rotations=[0, 90, 180, 270])
    skip_pages = PagesToSkip(frozenset({skipped}), page_object_numbers)

    full = list(open_pdfminer_pages_generator(file))
    partial = list(open_pdfminer_pages_generator(file, skip_pages=skip_pages))

    assert [layout.bbox for _, layout in partial] == [layout.bbox for _, layout in full]
    assert [layout.pageid for _, layout in partial] == [layout.pageid for _, layout in full]
    n_objects = [len(layout) for _, layout in full]
    assert min(n_objects) > 0
    n_objects[skipped] = 0
    assert [len(layout) for _, layout in partial] == n_objects


def test_open_pdfminer_pages_generator_decodes_no_stream_of_a_skipped_page(monkeypatch):
    file, page_object_numbers, (skipped_streams, other_streams) = _pdf_with_one_font_per_page(
        rotations=[0, 0]
    )
    decoded = set()
    decode = PDFStream.decode

    def recording_decode(stream):
        decoded.add(stream.objid)
        decode(stream)

    monkeypatch.setattr(PDFStream, "decode", recording_decode)

    list(open_pdfminer_pages_generator(file))
    assert decoded == skipped_streams | other_streams

    decoded.clear()
    skip_pages = PagesToSkip(frozenset({0}), page_object_numbers)
    list(open_pdfminer_pages_generator(file, skip_pages=skip_pages))
    assert decoded == other_streams


@pytest.mark.parametrize(
    "checked_pages",
    [
        pytest.param(lambda first, second: (first, first, second), id="another-page-at-the-index"),
        pytest.param(lambda first, second: (first,), id="more-pages-than-were-checked"),
        pytest.param(lambda first, second: (first, second, 99), id="fewer-pages-than-were-checked"),
    ],
)
def test_open_pdfminer_pages_generator_rejects_pages_that_were_not_checked(checked_pages):
    file, page_object_numbers, _ = _pdf_with_one_font_per_page(rotations=[0, 0])
    skip_pages = PagesToSkip(frozenset({2}), checked_pages(*page_object_numbers))

    with pytest.raises(ValueError, match="checked"):
        list(open_pdfminer_pages_generator(file, skip_pages=skip_pages))


def test_open_pdfminer_pages_generator_repairs_the_right_page_beside_a_skipped_one(monkeypatch):
    file, page_object_numbers, _ = _pdf_with_one_font_per_page(rotations=[0, 0, 0])
    skip_pages = PagesToSkip(frozenset({0}), page_object_numbers)
    process_page = CustomPDFPageInterpreter.process_page
    failures = [PSSyntaxError]

    def failing_once(self, page):
        if failures:
            raise failures.pop()
        process_page(self, page)

    monkeypatch.setattr(CustomPDFPageInterpreter, "process_page", failing_once)

    layouts = [layout for _, layout in open_pdfminer_pages_generator(file, skip_pages=skip_pages)]

    assert failures == []
    texts = ["".join(obj.get_text() for obj in layout).strip() for layout in layouts]
    assert texts == ["", "Page 1", "Page 2"]


def test_open_pdfminer_pages_generator_does_not_read_a_repaired_copy_when_skipping_pages():
    """The repaired copy has other object numbers, so the skipped page cannot be found in it."""
    file, page_object_numbers, _ = _pdf_with_one_font_per_page(rotations=[0, 0])
    skip_pages = PagesToSkip(frozenset({0}), page_object_numbers)
    get_pages = PDFPage.get_pages

    def failing_once():
        return patch.object(PDFPage, "get_pages", side_effect=[PSSyntaxError, get_pages(file)])

    with failing_once():
        assert len(list(open_pdfminer_pages_generator(file))) == 2
    with failing_once(), pytest.raises(PSSyntaxError):
        list(open_pdfminer_pages_generator(file, skip_pages=skip_pages))
