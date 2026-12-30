import copy
import io
import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from itertools import groupby
from typing import BinaryIO, Iterable, Iterator, List, Mapping, Optional, Tuple, Union

from pdfminer import settings as pdfminer_settings
from pdfminer.cmapdb import CMap, CMapDB
from pdfminer.converter import PDFPageAggregator
from pdfminer.encodingdb import EncodingDB, name2unicode
from pdfminer.layout import (
    LAParams,
    LTAnno,
    LTChar,
    LTComponent,
    LTContainer,
    LTFigure,
    LTImage,
    LTItem,
    LTPage,
    LTTextBox,
    LTTextBoxVertical,
    LTTextLine,
    LTTextLineHorizontal,
    LTTextLineVertical,
)
from pdfminer.pdffont import (
    PDFCIDFont,
    PDFFontError,
    PDFSimpleFont,
    PDFTrueTypeFont,
    PDFType1Font,
    PDFType3Font,
    Type1FontHeaderParser,
)
from pdfminer.pdfinterp import LITERAL_FONT, PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import (
    LITERALS_ASCII85_DECODE,
    LITERALS_ASCIIHEX_DECODE,
    LITERALS_FLATE_DECODE,
    PDFStream,
    dict_value,
    int_value,
    list_value,
    resolve1,
)
from pdfminer.psexceptions import PSEOF, PSSyntaxError
from pdfminer.psparser import PSLiteral, literal_name
from pdfminer.utils import Matrix, Plane, Rect, apply_matrix_rect
from pydantic import BaseModel

from unstructured.logger import logger
from unstructured.partition.utils.config import env_config
from unstructured.utils import requires_dependencies

_RE_CIDRANGE_BLOCK = re.compile(rb"begincidrange\s+(.*?)\s+endcidrange", re.DOTALL)
_RE_CIDRANGE_ENTRY = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s+(\d+)")
_RE_CIDCHAR_BLOCK = re.compile(rb"begincidchar\s+(.*?)\s+endcidchar", re.DOTALL)
_RE_CIDCHAR_ENTRY = re.compile(rb"<([0-9A-Fa-f]+)>\s+(\d+)")
_RE_WMODE = re.compile(rb"/WMode\s+(\d+)")

# Cap on decompressed CMap stream size to bound regex/parse cost before any mapping
# cap kicks in. Real-world embedded CMaps are typically a few hundred bytes; even
# large CJK CMaps are well under 100 KB.
_MAX_CMAP_STREAM_BYTES = 1_000_000

# Cap on total code-to-CID mappings to prevent malicious PDFs from causing excessive
# memory/CPU usage via huge begincidrange spans. 131072 covers all real-world fonts
# (single-byte: max 256, double-byte CJK: typically ~20-30K glyphs).
_MAX_CODE2CID_MAPPINGS = 131072


def _parse_embedded_cmap_stream(data: bytes) -> CMap:
    """Parse an embedded CMap stream into a CMap with a populated code2cid mapping.

    pdfminer.six does not parse embedded Encoding CMap streams for CIDFonts — it only
    looks up the CMap name in its predefined database. When a PDF (e.g. produced by
    Prince XML) embeds a custom CMap as a stream, pdfminer silently falls back to an
    empty CMap and all text using that font is lost.

    This function parses the begincidrange/begincidchar sections from the raw CMap
    stream and builds the code2cid dict that CMap.decode() uses. It also extracts
    WMode (writing mode: 0=horizontal, 1=vertical) when present.
    """
    if len(data) > _MAX_CMAP_STREAM_BYTES:
        logger.warning(
            "Embedded CMap stream too large (%d bytes, limit %d), skipping",
            len(data),
            _MAX_CMAP_STREAM_BYTES,
        )
        return CMap()

    code2cid: dict[int, object] = {}
    total_mappings = 0

    for match in _RE_CIDRANGE_BLOCK.finditer(data):
        entries = _RE_CIDRANGE_ENTRY.findall(match.group(1))
        for start_hex, end_hex, cid_str in entries:
            start_bytes = bytes.fromhex(start_hex.decode("ascii"))
            end_bytes = bytes.fromhex(end_hex.decode("ascii"))
            start_cid = int(cid_str)
            code_len = len(start_bytes)
            start_val = int.from_bytes(start_bytes, "big")
            end_val = int.from_bytes(end_bytes, "big")

            if end_val < start_val:
                continue
            range_size = end_val - start_val + 1
            if total_mappings + range_size > _MAX_CODE2CID_MAPPINGS:
                logger.warning(
                    "Embedded CMap would exceed %d mappings; discarding partial CMap",
                    _MAX_CODE2CID_MAPPINGS,
                )
                return CMap()
            for i in range(range_size):
                code_val = start_val + i
                cid = start_cid + i
                if code_len == 1:
                    code2cid[code_val] = cid
                else:
                    code_bytes = code_val.to_bytes(code_len, "big")
                    d = code2cid
                    for b in code_bytes[:-1]:
                        if b not in d:
                            d[b] = {}
                        d = d[b]  # type: ignore[assignment]
                    d[code_bytes[-1]] = cid
            total_mappings += range_size

    for match in _RE_CIDCHAR_BLOCK.finditer(data):
        entries = _RE_CIDCHAR_ENTRY.findall(match.group(1))
        for code_hex, cid_str in entries:
            if total_mappings >= _MAX_CODE2CID_MAPPINGS:
                logger.warning(
                    "Embedded CMap exceeded %d mappings; discarding partial CMap",
                    _MAX_CODE2CID_MAPPINGS,
                )
                return CMap()
            code_bytes = bytes.fromhex(code_hex.decode("ascii"))
            cid = int(cid_str)
            if len(code_bytes) == 1:
                code2cid[code_bytes[0]] = cid
            else:
                d = code2cid
                for b in code_bytes[:-1]:
                    if b not in d:
                        d[b] = {}
                    d = d[b]  # type: ignore[assignment]
                d[code_bytes[-1]] = cid
            total_mappings += 1

    cmap = CMap()
    cmap.code2cid = code2cid

    wmode_match = _RE_WMODE.search(data)
    if wmode_match and int(wmode_match.group(1)) != 0:
        cmap.attrs["WMode"] = int(wmode_match.group(1))

    return cmap


def _flate_decode_with_limit(data: bytes, limit: int) -> Optional[bytes]:
    """Decompress Flate data with a hard output size limit.

    Returns None if the decompressed output would exceed `limit` bytes,
    without fully materializing the result.
    """
    decomp = zlib.decompressobj()
    out = bytearray()
    try:
        out.extend(decomp.decompress(data, limit + 1))
        if len(out) > limit or decomp.unconsumed_tail:
            return None
        out.extend(decomp.flush(limit + 1 - len(out)))
        if len(out) > limit:
            return None
    except zlib.error:
        return None
    return bytes(out)


def _decode_pdfstream_with_limit(stream: PDFStream, max_decoded_bytes: int) -> Optional[bytes]:
    """Decode a PDFStream with a hard output size limit, without mutating the stream.

    Unlike PDFStream.get_data(), this never assigns to stream.data or stream.rawdata.
    Returns None if the decoded output exceeds the limit or uses an unsupported filter.
    """
    raw = stream.get_rawdata()
    if raw is None:
        # Stream was already decoded elsewhere; check the cached result.
        data = stream.data
        if data is None or len(data) > max_decoded_bytes:
            return None
        return data

    data = raw

    if stream.decipher:
        if stream.objid is None or stream.genno is None:
            logger.debug("Encrypted CMap stream missing objid/genno; skipping")
            return None
        data = stream.decipher(stream.objid, stream.genno, data, stream.attrs)

    for filt, params in stream.get_filters():
        if filt in LITERALS_FLATE_DECODE:
            result = _flate_decode_with_limit(data, max_decoded_bytes)
            if result is None:
                logger.warning(
                    "Embedded CMap stream exceeded %d bytes during decompression; skipping",
                    max_decoded_bytes,
                )
                return None
            data = result
        elif filt in LITERALS_ASCII85_DECODE:
            from pdfminer.ascii85 import ascii85decode

            data = ascii85decode(data)
        elif filt in LITERALS_ASCIIHEX_DECODE:
            from pdfminer.ascii85 import asciihexdecode

            data = asciihexdecode(data)
        else:
            logger.debug("Unsupported embedded CMap filter %r; skipping", filt)
            return None

        if len(data) > max_decoded_bytes:
            logger.warning(
                "Embedded CMap stream exceeded %d bytes after filter; skipping",
                max_decoded_bytes,
            )
            return None

    return data


class CustomPDFCIDFont(PDFCIDFont):
    """A CIDFont subclass that handles embedded Encoding CMap streams at construction time.

    pdfminer.six's PDFCIDFont.get_cmap_from_spec only looks up CMap names in its
    predefined database. When a PDF embeds a custom CMap as a stream, pdfminer falls
    back to an empty CMap and all text is lost.

    This subclass overrides get_cmap_from_spec to parse the embedded stream when the
    name lookup fails. Because this runs during __init__, all constructor-time state
    (vertical mode, widths, displacements) is derived from the correct CMap.
    """

    def get_cmap_from_spec(self, spec: Mapping, strict: bool):
        cmap_name = self._get_cmap_name(spec, strict)
        try:
            return CMapDB.get_cmap(cmap_name)
        except CMapDB.CMapNotFound as e:
            encoding = resolve1(spec.get("Encoding"))
            if isinstance(encoding, PDFStream):
                try:
                    data = _decode_pdfstream_with_limit(encoding, _MAX_CMAP_STREAM_BYTES)
                    if data is not None:
                        cmap = _parse_embedded_cmap_stream(data)
                        if cmap.code2cid:
                            logger.debug(
                                "Parsed embedded CMap stream %r (%d code mappings)",
                                cmap_name,
                                len(cmap.code2cid),
                            )
                            return cmap
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    UnicodeDecodeError,
                    zlib.error,
                    PSSyntaxError,
                ) as exc:
                    logger.warning(
                        "Failed to parse embedded CMap stream %r: %s",
                        cmap_name,
                        exc,
                        exc_info=True,
                    )
            if strict:
                raise PDFFontError(e) from e
            return CMap()


def _assign_glyph_name(characters: dict[int, str], code: int, glyph_name: str) -> None:
    """Make `glyph_name` the glyph of `code`, replacing whatever `characters` had for it.

    A name that does not denote a character, such as ``/.notdef`` or ``/g123``, removes the
    code, because the earlier character is no longer the glyph being drawn. pdfminer.six keeps
    the earlier character instead.
    """
    try:
        characters[code] = name2unicode(glyph_name)
    except (KeyError, ValueError):
        characters.pop(code, None)


def _font_program_glyph_characters(font_file: PDFStream) -> dict[int, str]:
    """Map character codes to characters as assigned by an embedded Type 1 font program."""
    header = font_file.get_data()[: int_value(font_file["Length1"])]
    parser = Type1FontHeaderParser(io.BytesIO(header))
    characters: dict[int, str] = {}
    while True:
        try:
            code, glyph_name = parser.nextobject()
        except PSEOF:
            return characters
        _assign_glyph_name(characters, code, glyph_name)


def _is_symbolic_font(spec: Mapping) -> bool:
    """True when the font draws symbols, so a Latin encoding does not say what they are."""
    if literal_name(resolve1(spec.get("BaseFont"))) in ("Symbol", "ZapfDingbats"):
        return True
    descriptor = dict_value(spec.get("FontDescriptor", {}))
    return bool(int_value(descriptor.get("Flags", 0)) & 4)  # -- bit 3 is "Symbolic" --


def _encoding_glyph_characters(font: PDFSimpleFont, spec: Mapping) -> Mapping[int, str]:
    """Map each character code of a simple font to the character its glyph name denotes.

    Only codes whose glyph is named by the font's explicit encoding are included: a
    predefined encoding named by ``/Encoding`` or ``/BaseEncoding``, the resolvable names
    in ``/Differences``, or the encoding read from an embedded Type 1 font program. The last
    name given to a code decides, and a code whose last name does not denote a character is
    left out. A symbolic font such as Wingdings contributes only its ``/Differences``: a
    predefined encoding would turn its symbols into letters. An implicit base encoding
    contributes nothing: the PDF then takes it from the font program, which pdfminer.six does
    not read, so pdfminer.six's default for it is only a guess.
    """
    if "Encoding" not in spec:
        # -- PDFType1Font sets `fontfile` when it reads the encoding from an embedded font
        # -- program; every other font without /Encoding has only an implicit encoding.
        font_file = getattr(font, "fontfile", None)
        return {} if font_file is None else _font_program_glyph_characters(font_file)

    predefined_encodings = {} if _is_symbolic_font(spec) else EncodingDB.encodings
    encoding = resolve1(spec["Encoding"])
    if not isinstance(encoding, dict):
        return predefined_encodings.get(literal_name(encoding), {})

    base_name = literal_name(encoding["BaseEncoding"]) if "BaseEncoding" in encoding else None
    characters = dict(predefined_encodings.get(base_name, {})) if base_name else {}
    code = 0
    for item in list_value(encoding.get("Differences", [])):
        if isinstance(item, int):
            code = item
        elif isinstance(item, PSLiteral):
            _assign_glyph_name(characters, code, item.name)
            code += 1
    return characters


class GlyphNameFallbackMixin:
    """Recover characters that a simple font's ToUnicode CMap maps to U+0000.

    Some producers emit ToUnicode entries of ``<0000>`` for glyphs they could not map,
    most often ligatures such as "fi", "ff" and "ffi". pdfminer.six trusts the CMap and
    emits a NUL character in place of the glyph, so "efficient" comes out as "e\\x00cient".
    The font's encoding usually still names the glyph (``/Differences [... /ffi ...]``),
    and that name maps to the right character, so it is used whenever the CMap yields NUL.
    When the encoding does not establish a character for the code, NUL is kept.
    """

    def __init__(self, rsrcmgr: PDFResourceManager, spec: Mapping) -> None:
        super().__init__(rsrcmgr, spec)  # type: ignore[call-arg]
        self._encoding_glyph_characters = _encoding_glyph_characters(
            self,  # type: ignore[arg-type]
            spec,
        )

    def to_unichr(self, cid: int) -> str:
        text = super().to_unichr(cid)  # type: ignore[misc]
        if text == "\x00":
            return self._encoding_glyph_characters.get(cid, text)
        return text


class CustomPDFType1Font(GlyphNameFallbackMixin, PDFType1Font):
    pass


class CustomPDFTrueTypeFont(GlyphNameFallbackMixin, PDFTrueTypeFont):
    pass


class CustomPDFType3Font(GlyphNameFallbackMixin, PDFType3Font):
    pass


_CUSTOM_FONT_CLASSES = {
    "Type1": CustomPDFType1Font,
    "MMType1": CustomPDFType1Font,
    "TrueType": CustomPDFTrueTypeFont,
    "Type3": CustomPDFType3Font,
    "CIDFontType0": CustomPDFCIDFont,
    "CIDFontType2": CustomPDFCIDFont,
}


class CustomPDFResourceManager(PDFResourceManager):
    """A resource manager that constructs the custom font classes above.

    CID fonts resolve embedded CMap streams during construction, so all constructor-time
    state (WMode, widths) is correct; simple fonts recover glyphs that their ToUnicode CMap
    maps to U+0000. Type0 fonts are delegated to pdfminer, which builds their descendant
    font through this method again, so they end up on the custom CID font class too.
    """

    def get_font(self, objid, spec):
        subtype = literal_name(spec["Subtype"]) if "Subtype" in spec else "Type1"
        font_class = _CUSTOM_FONT_CLASSES.get(subtype)
        if font_class is None:
            return super().get_font(objid, spec)

        if objid and objid in self._cached_fonts:
            return self._cached_fonts[objid]
        if pdfminer_settings.STRICT and spec.get("Type") is not LITERAL_FONT:
            raise PDFFontError("Type is not /Font")
        font = font_class(self, spec)
        if objid and self.caching:
            self._cached_fonts[objid] = font
        return font


US_LETTER = (0.0, 0.0, 612.0, 792.0)


class CustomPDFPageInterpreter(PDFPageInterpreter):
    """a custom pdfminer page interpreter that adds character render mode information to LTChar
    object as `rendermode` attribute. This is intended to be used to detect invisible text.

    It also interprets each page with a usable MediaBox whose endpoints are ordered (lower-left
    first), see `process_page`."""

    def process_page(self, page: PDFPage) -> None:
        """Interpret `page` after ordering its MediaBox endpoints.

        A PDF rectangle may list its corners in any order, so `[612 792 0 0]` is the same box as
        `[0 0 612 792]`. pdfminer derives the content transform from the endpoints as written
        but builds the `LTPage` box from the absolute width and height at the origin, so
        reversed endpoints would shift every item away from the page box. Ordering the endpoints
        first keeps content and page box in the same frame.

        A MediaBox without any area becomes US Letter, the size PDFium renders such a page at and
        pdfminer's own default for a missing or malformed MediaBox. Otherwise all of the page's
        text would count as off the page.
        """
        x0, y0, x1, y1 = page.mediabox
        if x0 == x1 or y0 == y1:
            x0, y0, x1, y1 = US_LETTER
        page.mediabox = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        super().process_page(page)

    def _patch_current_chars_with_render_mode(self, start: int):
        """Record render mode and, for fast extraction, the writing direction of this run."""
        cur_item = getattr(self.device, "cur_item", None)
        if not cur_item:
            return
        render_mode = self.textstate.render
        chars = getattr(cur_item, "_objs", ())[start:]
        direction = 0
        font = self.textstate.font
        if (
            chars
            and isinstance(self.device, CustomPDFPageAggregator)
            and self.device.auto_detect_vertical
            and font
        ):
            # Only regroup rotated horizontal fonts. The matrix includes page rotation.
            dx, dy = chars[0].matrix[:2]
            # Only switch grouping within about 9.5 degrees of vertical. Diagonal watermarks
            # can satisfy both of PDFMiner's alignment tests and split into single letters.
            if not font.is_vertical() and abs(dy) > 6 * abs(dx):
                direction = 1 if dy > 0 else -1
                cur_item.has_vertical = True
        for obj in chars:
            if isinstance(obj, LTChar):
                obj.rendermode = render_mode
                if direction:
                    obj.vertical_direction = direction

    def do_TJ(self, seq):
        start = len(getattr(getattr(self.device, "cur_item", None), "_objs", ()))
        super().do_TJ(seq)
        self._patch_current_chars_with_render_mode(start)


def _vertical_direction(char: LTItem) -> int:
    """Return 1 for upward text, -1 for downward text and 0 for standard grouping."""
    return getattr(char, "vertical_direction", 0)


class _DirectionalPage(LTPage):
    """Keep horizontal lines separate from rotated labels on the same page."""

    has_vertical = False

    def group_objects(
        self, laparams: LAParams, objs: Iterable[LTComponent]
    ) -> Iterator[LTTextLine]:
        """Let PDFMiner group each consecutive run along its writing axis."""
        if not self.has_vertical:
            yield from super().group_objects(laparams, objs)
            return

        page_chars = list(objs)

        def direction_at(i: int) -> int:
            """Keep an isolated rotated symbol in the horizontal line it touches."""
            char = page_chars[i]
            direction = _vertical_direction(char)
            if not direction:
                return 0
            neighbors = [page_chars[j] for j in (i - 1, i + 1) if 0 <= j < len(page_chars)]
            if any(_vertical_direction(other) for other in neighbors):
                return direction
            if any(_horizontally_aligned(char, other, laparams) for other in neighbors):
                return 0
            return direction

        lines: list[LTTextLine] = []
        for direction, indices in groupby(range(len(page_chars)), direction_at):
            run = (page_chars[i] for i in indices)
            if direction:
                lines.extend(_group_vertical_lines(laparams, run))
            else:
                lines.extend(super().group_objects(laparams, run))

        in_column = self._rotated_lines_in_columns(lines, laparams)
        for line in lines:
            if line in in_column:
                chars = (obj for obj in line if isinstance(obj, LTChar))
                yield from super().group_objects(laparams, chars)
            else:
                yield line

    def _rotated_lines_in_columns(
        self, lines: list[LTTextLine], laparams: LAParams
    ) -> set[LTTextLine]:
        """Find downward-rotated lines that continue a column of upright single characters."""
        singles = [
            line
            for line in lines
            if isinstance(line, LTTextLineHorizontal)
            and len(line) == 1
            and isinstance(line._objs[0], LTChar)
            and line._objs[0].upright
            and not line.is_empty()
        ]
        if not singles:
            return set()

        rotated_chars: dict[LTTextLine, LTTextLineVertical] = {}
        for line in lines:
            if isinstance(line, LTTextLineVertical) and _vertical_direction(line._objs[0]) < 0:
                for char in line._objs:
                    if isinstance(char, LTChar) and not char.get_text().isspace():
                        char_line = LTTextLineHorizontal(laparams.word_margin)
                        char_line.add(char)
                        rotated_chars[char_line] = line

        # PDFMiner scales the neighbor tolerance by the querying line's height.
        plane: Plane[LTTextLine] = Plane(self.bbox)
        plane.extend(rotated_chars)
        return {
            rotated_chars[neighbor]
            for line in singles
            for neighbor in line.find_neighbors(plane, laparams.line_margin)
        }

    def analyze(self, laparams: LAParams) -> None:
        """PDFMiner assumes vertical lines run downwards and columns run right to left."""
        super().analyze(laparams)
        if not self.has_vertical:
            return
        for box in self:
            if not isinstance(box, LTTextBoxVertical):
                continue
            upward = [line for line in box if _vertical_direction(line._objs[0]) > 0]
            if len(upward) == len(box):
                box._objs.sort(key=lambda line: line.x1)
            for line in upward:
                if line.word_margin:
                    _add_upward_spaces(line)


def _horizontally_aligned(first: LTComponent, second: LTComponent, laparams: LAParams) -> bool:
    """Apply PDFMiner's horizontal alignment test to adjacent characters."""
    return (
        first.is_voverlap(second)
        and first.voverlap(second) > min(first.height, second.height) * laparams.line_overlap
        and first.hdistance(second) < max(first.width, second.width) * laparams.char_margin
    )


def _vertically_aligned(first: LTComponent, second: LTComponent, laparams: LAParams) -> bool:
    """Apply PDFMiner's vertical alignment test to adjacent characters."""
    return (
        first.is_hoverlap(second)
        and first.hoverlap(second) > min(first.width, second.width) * laparams.line_overlap
        and first.vdistance(second) < max(first.height, second.height) * laparams.char_margin
    )


def _group_vertical_lines(
    laparams: LAParams, chars: Iterator[LTComponent]
) -> Iterator[LTTextLineVertical]:
    # Use only PDFMiner's vertical alignment test: overprinted glyphs can satisfy both.
    previous = next(chars)
    line = LTTextLineVertical(laparams.word_margin)
    line.add(previous)
    for char in chars:
        if not _vertically_aligned(previous, char, laparams):
            yield line
            line = LTTextLineVertical(laparams.word_margin)
        line.add(char)
        previous = char
    yield line


def _add_upward_spaces(line: LTTextLine) -> None:
    """Mirror LTTextLineVertical.add's word gap test for increasing y coordinates."""
    items: list[LTChar | LTAnno] = []
    previous = None
    for item in line:
        if (
            isinstance(item, LTChar)
            and isinstance(previous, LTChar)
            and item.y0 - previous.y1 > line.word_margin * max(item.width, item.height)
        ):
            items.append(LTAnno(" "))
        items.append(item)
        previous = item
    line._objs = items


class CustomPDFPageAggregator(PDFPageAggregator):
    """A pdfminer page aggregator that gives each Form XObject figure its true page-space box.

    pdfminer's `LTFigure` reads the rectangle it is given as an origin plus width and height, but
    a Form XObject's `/BBox` lists two corners. The two readings agree only when the form's
    origin is at (0, 0); otherwise the figure box misses the form's content. This aggregator
    replaces that box with the form's `/BBox` corners transformed by the form and page matrices,
    which is the area the form can draw in.
    """

    auto_detect_vertical = False

    def begin_page(self, page: PDFPage, ctm: Matrix) -> None:
        """Keep PDFMiner's page geometry and apply grouping before layout analysis."""
        super().begin_page(page, ctm)
        if self.auto_detect_vertical:
            self.cur_item = _DirectionalPage(self.pageno, self.cur_item.bbox)

    def begin_figure(self, name: str, bbox: Rect, matrix: Matrix) -> None:
        super().begin_figure(name, bbox, matrix)
        figure = self.cur_item
        x0, y0, x1, y1 = bbox
        corners = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        figure.set_bbox(apply_matrix_rect(figure.matrix, corners))

    def end_figure(self, name: str) -> None:
        """Group rotated runs in place because PDFMiner skips layout analysis inside forms."""
        figure = self.cur_item
        if self.laparams is not None and getattr(figure, "has_vertical", False):
            items: list[LTComponent] = []
            for direction, run in groupby(figure, _vertical_direction):
                if not direction:
                    items.extend(run)
                    continue
                for line in _group_vertical_lines(self.laparams, run):
                    if direction > 0 and line.word_margin:
                        _add_upward_spaces(line)
                    if items and isinstance(items[-1], LTTextLineVertical):
                        LTContainer.add(items[-1], LTAnno(" "))
                    items.append(line)
            figure._objs = items
        super().end_figure(name)


class PDFMinerConfig(BaseModel):
    line_overlap: Optional[float] = None
    word_margin: Optional[float] = None
    line_margin: Optional[float] = None
    char_margin: Optional[float] = None
    detect_vertical: Optional[bool] = None


def _get_laparams(pdfminer_config: Optional[PDFMinerConfig] = None) -> LAParams:
    return LAParams(**(pdfminer_config.model_dump(exclude_none=True) if pdfminer_config else {}))


def init_pdfminer(
    pdfminer_config: Optional[PDFMinerConfig] = None, *, auto_detect_vertical: bool = False
):
    """Create a PDFMiner device and interpreter, respecting explicit layout parameters."""
    rsrcmgr = CustomPDFResourceManager()

    device = CustomPDFPageAggregator(rsrcmgr, laparams=_get_laparams(pdfminer_config))
    device.auto_detect_vertical = auto_detect_vertical and (
        pdfminer_config is None or pdfminer_config.detect_vertical is None
    )
    interpreter = CustomPDFPageInterpreter(rsrcmgr, device)

    return device, interpreter


def extract_image_objects(parent_object: LTItem) -> List[LTImage]:
    """Recursively extracts image objects from a given parent object in a PDF document."""
    objects = []

    if isinstance(parent_object, LTImage):
        objects.append(parent_object)
    elif isinstance(parent_object, LTContainer):
        for child in parent_object:
            objects.extend(extract_image_objects(child))

    return objects


def extract_text_objects(parent_object: LTItem) -> List[LTTextLine]:
    """Recursively extracts text objects from a given parent object in a PDF document."""
    objects = []

    if isinstance(parent_object, LTTextLine):
        objects.append(parent_object)
    elif isinstance(parent_object, LTContainer):
        for child in parent_object:
            objects.extend(extract_text_objects(child))

    return objects


def overlaps_page(item: LTComponent, page_layout: LTPage) -> bool:
    """Return whether a pdfminer layout item overlaps the visible area of its page.

    pdfminer places every layout item in the same frame as the page's MediaBox, which
    ``page_layout.bbox`` spans. A content stream can position text or images beyond those
    bounds; such items are never rendered on the page. An item is on the page unless its box
    lies entirely outside the page box: items that partially overlap the page count as on it,
    and items that only touch a page edge from outside do not. Whether a box has a usable,
    positive size is left to the caller.

    A figure (a Form XObject or an image wrapper) is on the page when any of its contents is,
    matching how text and images inside figures are judged on their own elsewhere. A form's box
    is only the area it may draw in: it can overlap the page while everything the form draws
    lies outside it. A text box is likewise on the page when any of its lines is.

    pdfminer derives a character's box from the descent its font declares, and a wrong value can
    move the box of visible text off the page. Text is therefore also on the page when any of its
    characters is drawn from a point inside it.
    """
    if isinstance(item, (LTFigure, LTTextBox)):
        return any(overlaps_page(child, page_layout) for child in item)
    if (
        item.x0 < page_layout.x1
        and item.x1 > page_layout.x0
        and item.y0 < page_layout.y1
        and item.y1 > page_layout.y0
    ):
        return True
    if isinstance(item, LTTextLine):
        return any(overlaps_page(char, page_layout) for char in item if isinstance(char, LTChar))
    if isinstance(item, LTChar):
        x, y = item.matrix[4:]
        return page_layout.x0 < x < page_layout.x1 and page_layout.y0 < y < page_layout.y1
    return False


def drop_offpage_text_lines(
    item: LTItem, page_layout: LTPage, pdfminer_config: Optional[PDFMinerConfig] = None
) -> LTItem:
    """Return `item` without the text lines that lie entirely outside the page.

    A text box or figure can hold both visible and off-page text. Whole lines are kept or dropped,
    so a line that straddles a page edge keeps all of its text. The rest keeps its order, and
    `item` itself is returned when nothing has to be dropped; it is never modified.

    A text box is rebuilt from its remaining lines, so its box spans only those. The characters
    directly inside a figure are not grouped into lines by pdfminer's page analysis, so they are
    grouped here with the same settings. A space takes the place of each dropped line, because the
    text before and after it was not adjacent. Everything else in the figure stays, since its
    images and shapes separate paragraphs.
    """
    if isinstance(item, LTTextBox):
        lines = [line for line in item if overlaps_page(line, page_layout)]
        if len(lines) == len(item):
            return item
        text_box = type(item)()
        text_box.index = item.index
        text_box.extend(lines)
        return text_box

    if not isinstance(item, LTFigure):
        return item

    chars = [child for child in item if isinstance(child, LTChar)]
    replacements: dict[int, List[LTItem]] = {}
    if not all(overlaps_page(char, page_layout) for char in chars):
        laparams = _get_laparams(pdfminer_config)
        for vertical, run in groupby(item, lambda child: isinstance(child, LTTextLineVertical)):
            if vertical:
                continue
            run_chars = [child for child in run if isinstance(child, LTChar)]
            if not run_chars:
                continue
            for line in item.group_objects(laparams, run_chars):
                if not overlaps_page(line, page_layout):
                    line_chars = [char for char in line if isinstance(char, LTChar)]
                    replacements.update({id(char): [] for char in line_chars})
                    replacements[id(line_chars[0])] = [LTAnno(" ")]
    for child in item:
        if isinstance(child, LTTextLineVertical) and not overlaps_page(child, page_layout):
            replacements[id(child)] = [LTAnno(" ")]
        if isinstance(child, LTFigure):
            visible_child = drop_offpage_text_lines(child, page_layout, pdfminer_config)
            if visible_child is not child:
                replacements[id(child)] = [visible_child]
    if not replacements:
        return item
    figure = copy.copy(item)
    figure._objs = [new for child in item for new in replacements.get(id(child), [child])]
    return figure


def rect_to_bbox(
    rect: Tuple[float, float, float, float],
    height: float,
) -> Tuple[float, float, float, float]:
    """
    Converts a PDF rectangle coordinates (x1, y1, x2, y2) to a bounding box in the specified
    coordinate system where the vertical axis is measured from the top of the page.

    Args:
        rect (Tuple[float, float, float, float]): A tuple representing a PDF rectangle
            coordinates (x1, y1, x2, y2).
        height (float): The height of the page in the specified coordinate system.

    Returns:
        Tuple[float, float, float, float]: A tuple representing the bounding box coordinates
        (x1, y1, x2, y2) with the y-coordinates adjusted to be measured from the top of the page.
    """
    x1, y2, x2, y1 = rect
    y1 = height - y1
    y2 = height - y2
    return (x1, y1, x2, y2)


def _is_duplicate_char(char1: LTChar, char2: LTChar, threshold: float) -> bool:
    """Detect if two characters are duplicates caused by fake bold rendering.

    Some PDF generators create bold text by rendering the same character twice at slightly
    offset positions. This function detects such duplicates by checking if two characters
    have the same text content and overlapping bounding boxes.

    Key insight: Fake-bold duplicates OVERLAP significantly, while legitimate consecutive
    identical letters (like "ll" in "skills") are ADJACENT with minimal/no overlap.

    Args:
        char1: First LTChar object.
        char2: Second LTChar object.
        threshold: Maximum pixel distance to consider as duplicate.

    Returns:
        True if char2 appears to be a duplicate of char1.
    """
    # Must be the same character
    if char1.get_text() != char2.get_text():
        return False

    # Calculate horizontal and vertical distances between character origins
    x_diff = abs(char1.x0 - char2.x0)
    y_diff = abs(char1.y0 - char2.y0)

    # Characters must be very close in position
    if x_diff >= threshold or y_diff >= threshold:
        return False

    # Additional check: Calculate bounding box overlap to distinguish
    # fake-bold (high overlap) from legitimate doubles (low/no overlap)

    vertical = _vertical_direction(char1) != 0
    start1, end1 = (char1.y0, char1.y1) if vertical else (char1.x0, char1.x1)
    start2, end2 = (char2.y0, char2.y1) if vertical else (char2.x0, char2.x1)
    overlap = max(0, min(end1, end2) - max(start1, start2))
    avg_length = ((end1 - start1) + (end2 - start2)) / 2
    overlap_ratio = overlap / avg_length if avg_length > 0 else 0

    # Fake-bold duplicates typically have >70% overlap
    # Legitimate consecutive letters have <30% overlap (or none)
    # Use configurable threshold (default 50%) to be conservative
    overlap_ratio_threshold = env_config.PDF_CHAR_OVERLAP_RATIO_THRESHOLD
    return overlap_ratio > overlap_ratio_threshold


def deduplicate_chars_in_text_line(text_line: LTTextLine, threshold: float) -> str:
    """Extract text from an LTTextLine with duplicate characters removed.

    Some PDFs create bold text by rendering each character twice at slightly offset
    positions. This function removes such duplicates by keeping only the first instance
    when two identical characters appear at nearly the same position.

    Args:
        text_line: An LTTextLine object containing characters to extract.
        threshold: Maximum pixel distance to consider characters as duplicates.
                   Set to 0 to disable deduplication.

    Returns:
        The extracted text with duplicate characters removed.
    """
    if threshold <= 0:
        return text_line.get_text()

    # Build deduplicated text while preserving non-LTChar items (like LTAnno for spaces)
    result_parts: List[str] = []
    last_ltchar: Optional[LTChar] = None

    for item in text_line:
        if isinstance(item, LTChar):
            # Check if this is a duplicate of the last LTChar
            if last_ltchar is not None and _is_duplicate_char(last_ltchar, item, threshold):
                # Skip this duplicate character
                continue
            last_ltchar = item
            result_parts.append(item.get_text())
        else:
            # Non-LTChar items (e.g., LTAnno for spaces) - keep as-is
            if hasattr(item, "get_text"):
                result_parts.append(item.get_text())

    return "".join(result_parts)


def get_text_with_deduplication(
    text_obj: Union[LTTextLine, LTContainer, LTItem],
    threshold: float,
) -> str:
    """Get text from a text object with optional character deduplication.

    This is the main entry point for extracting text with fake-bold deduplication.
    It handles LTTextLine objects and recursively processes containers.

    Args:
        text_obj: An LTTextLine, LTContainer, or other LTItem object.
        threshold: Maximum pixel distance to consider characters as duplicates.
                   Set to 0 to disable deduplication.

    Returns:
        The extracted text with duplicate characters removed.
    """
    if isinstance(text_obj, LTTextLine):
        return deduplicate_chars_in_text_line(text_obj, threshold)
    elif isinstance(text_obj, LTContainer):
        parts: List[str] = []
        for child in text_obj:
            if isinstance(child, LTTextLine):
                parts.append(deduplicate_chars_in_text_line(child, threshold))
            elif hasattr(child, "get_text"):
                parts.append(child.get_text())
        return "".join(parts)
    elif hasattr(text_obj, "get_text"):
        return text_obj.get_text()
    return ""


@dataclass(frozen=True)
class PagesToSkip:
    """Pages PDFMiner must not read, tied to the exact pages that decision was made on.

    pypdf checks the pages and PDFMiner reads them, and the two can list the pages of a damaged
    or crafted PDF differently. An index alone could then skip the wrong page, so PDFMiner reads
    the document only while it finds the same page objects in the same order.
    """

    indexes: frozenset[int]
    """Zero-based indexes of the pages to skip."""
    page_object_numbers: tuple[int, ...]
    """PDF object number of every page that was checked, in document order."""

    def is_skipped(self, index: int, page_object_number: Optional[int]) -> bool:
        """Whether to skip the page PDFMiner found at `index`; raises if it was not checked."""
        if self.page_object_numbers[index : index + 1] != (page_object_number,):
            raise ValueError(f"PDFMiner page {index + 1} is not the page that was checked")
        return index in self.indexes


def _empty_page_layout(page: PDFPage, page_number: int) -> LTPage:
    """A layout of the page's size with nothing on it.

    This does not go through the interpreter, which loads a page's fonts, decompressing their
    streams, even when the page has no content to draw.
    """
    x0, y0, x1, y1 = page.mediabox
    width, height = abs(x1 - x0), abs(y1 - y0)
    if page.rotate in (90, 270):
        width, height = height, width
    return LTPage(page_number, (0, 0, width, height))


@requires_dependencies(["pikepdf", "pypdf"])
def open_pdfminer_pages_generator(
    fp: BinaryIO,
    password: Optional[str] = None,
    pdfminer_config: Optional[PDFMinerConfig] = None,
    skip_pages: Optional[PagesToSkip] = None,
    *,
    auto_detect_vertical: bool = False,
):
    """Open PDF pages using PDFMiner, handling and repairing invalid dictionary constructs.

    A page in `skip_pages` is yielded with an empty layout of its size and no annotations, and
    nothing it refers to is read. Raises if the pages are not the ones `skip_pages` was made for.
    """

    import pikepdf

    from unstructured.partition.pdf_image.pypdf_utils import get_page_data

    device, interpreter = init_pdfminer(
        pdfminer_config=pdfminer_config, auto_detect_vertical=auto_detect_vertical
    )
    with tempfile.TemporaryDirectory() as tmp_dir_path:
        tmp_file_path = os.path.join(tmp_dir_path, "tmp_file")
        try:
            pages = PDFPage.get_pages(fp, password=password or "")
            page_count = 0
            # Detect invalid dictionary construct for entire PDF
            for i, page in enumerate(pages):
                page_count += 1
                if skip_pages is not None and skip_pages.is_skipped(i, page.pageid):
                    page.annots = None
                    yield page, _empty_page_layout(page, page_number=device.pageno)
                    device.pageno += 1
                    continue
                try:
                    # Detect invalid dictionary construct for one page
                    interpreter.process_page(page)
                    page_layout = device.get_result()
                except PSSyntaxError:
                    logger.info("Detected invalid dictionary construct for PDFminer")
                    logger.info(f"Repairing the PDF page {i + 1} ...")
                    # find the error page from binary data fp
                    error_page_data = get_page_data(fp, page_number=i)
                    # repair the error page with pikepdf
                    with pikepdf.Pdf.open(error_page_data) as pdf:
                        pdf.save(tmp_file_path)
                    page = next(PDFPage.get_pages(open(tmp_file_path, "rb")))  # noqa: SIM115
                    interpreter.process_page(page)
                    page_layout = device.get_result()
                yield page, page_layout
            if skip_pages is not None and page_count != len(skip_pages.page_object_numbers):
                raise ValueError("PDFMiner found fewer pages than were checked")
        except PSSyntaxError:
            if skip_pages is not None:
                # -- the repaired copy renumbers its objects, so its pages can no longer be
                # -- matched to the ones that were checked --
                raise
            logger.info("Detected invalid dictionary construct for PDFminer")
            logger.info("Repairing the PDF document ...")
            # repair the entire doc with pikepdf
            with pikepdf.Pdf.open(fp) as pdf:
                pdf.save(tmp_file_path)
            pages = PDFPage.get_pages(open(tmp_file_path, "rb"))  # noqa: SIM115
            for page in pages:
                interpreter.process_page(page)
                page_layout = device.get_result()
                yield page, page_layout
