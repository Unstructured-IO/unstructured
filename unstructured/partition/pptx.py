"""Partitioner for PPTX documents.

PPTX files are PowerPoint 2007+ documents. These are XML-based and "open" (documented ISO standard),
unlike the `.ppt` format which was binary and proprietary.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from copy import copy, deepcopy
from functools import cached_property
from heapq import heappop, heappush
from typing import IO, Any, Container, Iterator, NamedTuple, Protocol, Sequence, cast

import pptx
from lxml import etree
from pptx.exc import PythonPptxError
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.opc.package import Part
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.presentation import Presentation
from pptx.shapes.autoshape import Shape
from pptx.shapes.base import BaseShape
from pptx.shapes.graphfrm import GraphicFrame
from pptx.shapes.group import GroupShape
from pptx.shapes.picture import Picture
from pptx.shapes.shapetree import _BaseGroupShapes  # pyright: ignore [reportPrivateUsage]
from pptx.slide import Slide
from pptx.text.text import _Paragraph  # pyright: ignore [reportPrivateUsage]

from unstructured.chunking import add_chunking_strategy
from unstructured.common.html_table import (
    HtmlTable,
    htmlify_matrix_of_cell_texts,
    htmlify_matrix_of_spanned_cell_texts,
)
from unstructured.documents.coordinates import PointSpace
from unstructured.documents.elements import (
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    EmailAddress,
    Image,
    Link,
    ListItem,
    NarrativeText,
    PageBreak,
    Table,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common.common import rewind_if_spooled
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.text_type import (
    is_email_address,
    is_possible_narrative_text,
    is_possible_title,
)
from unstructured.partition.utils.constants import PartitionStrategy
from unstructured.telemetry import partition_runtime_telemetry
from unstructured.utils import is_temp_file_path

DETECTION_ORIGIN = "pptx"
_DGM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
_MAX_CHART_CELLS = 100_000
_MAX_CHART_CHARS = 12_000_000
_MAX_CHART_POINTS = 300_000
_MAX_SMART_ART_PARAGRAPHS = 100_000
_MAX_SMART_ART_CHARS = 12_000_000


class _ChartLimit(Exception):
    """A chart would exceed the presentation's remaining extraction budget."""


class _ChartOutput(NamedTuple):
    text: str
    html: str | None
    cells: int
    chars: int


class _ChartBudget:
    def __init__(self) -> None:
        self.cells = _MAX_CHART_CELLS
        self.chars = _MAX_CHART_CHARS
        self.points = _MAX_CHART_POINTS
        self.warned = False

    def warn(self) -> None:
        if not self.warned:
            logger.warning("Skipping PPTX chart content exceeding presentation budget")
            self.warned = True

    def charge(self, text: str, copies: int = 1) -> None:
        # Reserve room for HTML escaping, including six-character numeric entities.
        cost = 6 * len(text) * copies
        if cost > self.chars:
            raise _ChartLimit
        self.chars -= cost


def _break_lines(text: str) -> str:
    """Line breaks (Shift+Enter, `a:br`) as newlines.

    python-pptx reads a line break as a vertical tab (`\\v`), which would otherwise reach the
    element text.
    """
    return text.replace("\v", "\n")


def _chart_cache(source: Any) -> Any:
    """Return locally cached chart data without resolving a workbook reference."""
    if source is None:
        return None
    caches = source.xpath(
        "./c:strRef/c:strCache | ./c:numRef/c:numCache | "
        "./c:multiLvlStrRef/c:multiLvlStrCache | ./c:strLit | ./c:numLit"
    )
    return caches[0] if caches else None


def _matching_category_caches(first: Any, series: Sequence[Any]) -> Iterator[Any]:
    """Yield later caches for the same reference type and range, in series order."""
    formula = first.find(f"*/{qn('c:f')}")
    if formula is None:
        return
    ref_tag = formula.getparent().tag
    ref_text = formula.text
    if not ref_text or not ref_text.strip():
        return
    for item in series[1:]:
        cache = _chart_cache(item.find(qn("c:cat")))
        if cache is None:
            continue
        ref = cache.getparent()
        if ref.tag == ref_tag and ref.findtext(qn("c:f")) == ref_text:
            yield cache


def _chart_cache_extent(cache: Any, limit: int) -> int:
    """Validate declared sizes and sparse indices before allocating chart rows."""
    if cache is None:
        return 0
    extent = 0
    for count in cache.iter(qn("c:ptCount")):
        size = int(count.get("val"))
        if size < 0 or size > _MAX_CHART_CELLS:
            raise ValueError("chart cache exceeds the output cell limit")
    for point in cache.iter(qn("c:pt")):
        index = int(point.get("idx"))
        if index >= limit:
            raise _ChartLimit
        if index < 0:
            raise ValueError("chart point index exceeds the output cell limit")
        extent = max(extent, index + 1)
    return extent


def _chart_cache_points(cache: Any) -> dict[int, str]:
    """Read explicit points by their original index, keeping empty values empty."""
    if cache is None:
        return {}
    points: dict[int, str] = {}
    for point in cache.findall(qn("c:pt")):
        index = int(point.get("idx"))
        if index in points:
            raise ValueError("chart cache contains duplicate point indices")
        value = point.find(qn("c:v"))
        points[index] = _break_lines(value.text or "") if value is not None else ""
    return points


def _chart_cached_text(source: Any) -> str:
    """Read a literal string or a locally cached single-cell chart reference."""
    if source is None:
        return ""
    values = source.xpath("./c:v | ./c:strRef/c:strCache/c:pt[@idx='0']/c:v")
    return _break_lines(values[0].text or "") if values else ""


def _chart_plot_rows(plot: Any, budget: _ChartBudget) -> list[list[str]]:
    """Build a bounded category table with index-aligned cached series values."""
    cell_limit = budget.cells
    if not cell_limit or not budget.points:
        raise _ChartLimit
    # Charge the scan even when a duplicate index or invalid cache later rejects the plot.
    for _ in plot.iter(qn("c:pt")):
        if not budget.points:
            raise _ChartLimit
        budget.points -= 1
    series = plot.findall(qn("c:ser"))
    if not series:
        return []
    first = series[0].find(qn("c:cat"))
    categories = _chart_cache(first)
    category_count = _chart_cache_extent(categories, cell_limit)
    levels = categories.findall(qn("c:lvl")) if categories is not None else []
    levels = levels or [categories]
    value_caches = [_chart_cache(item.find(qn("c:val"))) for item in series]
    row_count = max(
        category_count, *(_chart_cache_extent(cache, cell_limit) for cache in value_caches)
    )
    can_borrow = first is not None and categories is None
    if not row_count and not can_borrow:
        return []
    # Reject an oversized table before allocating a value map and a name per series.
    if (max(row_count, 1) + 1) * (len(levels) + len(series)) > cell_limit:
        raise _ChartLimit
    values = [_chart_cache_points(cache) for cache in value_caches]
    names = [_chart_cached_text(item.find(qn("c:tx"))) for item in series]
    for name in names:
        budget.charge(name)
    for points in values:
        for value in points.values():
            budget.charge(value)

    if can_borrow:
        # Only the optional labels are speculative. Scan and charge the series just once.
        for candidate in _matching_category_caches(first, series):
            trial = copy(budget)
            try:
                extent = _chart_cache_extent(candidate, cell_limit)
                count = candidate.find(qn("c:ptCount"))
                if not extent or count is None or extent > int(count.get("val")):
                    continue
                rows = _chart_rows_with_categories(
                    candidate.findall(qn("c:lvl")) or [candidate],
                    names,
                    values,
                    max(row_count, extent),
                    trial,
                )
            except (TypeError, ValueError, _ChartLimit):
                continue
            budget.cells, budget.chars = trial.cells, trial.chars
            return rows
    return _chart_rows_with_categories(levels, names, values, row_count, budget)


def _chart_rows_with_categories(
    levels: list[Any],
    names: list[str],
    values: list[dict[int, str]],
    row_count: int,
    budget: _ChartBudget,
) -> list[list[str]]:
    """Validate and charge the category columns before expanding the table."""
    if not row_count:
        return []
    depth = len(levels)
    cells = (row_count + 1) * (depth + len(names))
    if cells > budget.cells:
        raise _ChartLimit
    budget.cells -= cells

    labels = [_chart_cache_points(level) for level in reversed(levels)]
    headers = ["Category"] if depth == 1 else [f"Category {i + 1}" for i in range(depth)]
    for header in headers:
        budget.charge(header)
    for points in labels[:-1]:
        end = row_count
        for start in sorted(points, reverse=True):
            budget.charge(points[start], end - start)
            end = start
    for value in labels[-1].values():
        budget.charge(value)
    rows = [headers + names]
    parents = [""] * (depth - 1)
    for index in range(row_count):
        for level, points in enumerate(labels[:-1]):
            if index in points:
                parents[level] = points[index]
        row = [*parents, labels[-1].get(index, "")]
        for points in values:
            row.append(points.get(index, ""))
        rows.append(row)
    return rows


class _SmartArtBudget:
    """Limits the SmartArt output of a presentation, where many frames can show one graphic."""

    def __init__(self) -> None:
        self.paragraphs = _MAX_SMART_ART_PARAGRAPHS
        self.chars = _MAX_SMART_ART_CHARS
        self.warned = False

    @property
    def is_spent(self) -> bool:
        """True when not even a paragraph with one character fits."""
        return self.paragraphs < 1 or self.chars < 1

    def warn(self) -> None:
        if not self.warned:
            logger.warning("Skipping PPTX SmartArt text exceeding presentation budget")
            self.warned = True

    def charge(self, text: str) -> bool:
        """True when a paragraph with `text` still fits, in which case it is counted."""
        if self.paragraphs < 1 or len(text) > self.chars:
            return False
        self.paragraphs -= 1
        self.chars -= len(text)
        return True


class _SmartArtText:
    """Stands in for the text-frame of SmartArt paragraphs, which finds their hyperlinks."""

    def __init__(self, part: Part):
        self.part = part


def _iter_smart_art_paragraphs(data_part: Part) -> Iterator[tuple[_Paragraph, int]]:
    """Generate (paragraph, level) for each paragraph in the SmartArt stored in `data_part`.

    The text is stored as a set of points (`dgm:pt`), in no fixed order. A "parent-of" connection
    (`dgm:cxn`) places one point below another, and following those connections from the document
    point gives the outline shown in the SmartArt text pane.

    A connection also has two points of its own, `parTrans` and `sibTrans`. Those hold the text
    typed on an arrow, or the job title in a "Name and Title" organization chart. The text of a
    `sibTrans` point comes right after the item it belongs to, so it is placed one level below that
    item. Otherwise it would become the parent of the item's children.
    """
    data_model = parse_xml(data_part.blob)
    # -- a point with an equation is present twice under the same id, and the last one, meant for
    # -- older applications, has the equation as plain text --
    points = {pt.get("modelId"): pt for pt in data_model.iter(f"{_DGM}pt")}
    connections: defaultdict[str | None, list[Any]] = defaultdict(list)
    for cxn in data_model.iter(f"{_DGM}cxn"):
        if cxn.get("type", "parOf") == "parOf":
            connections[cxn.get("srcId")].append(cxn)
    for siblings in connections.values():
        # -- reversed because the last item added to the stack is the first one visited --
        siblings.sort(key=lambda cxn: int(cxn.get("srcOrd", 0)), reverse=True)

    def iter_point_paragraphs(point_id: str | None) -> Iterator[_Paragraph]:
        # -- each point is used once, so a malformed diagram with a loop cannot repeat it --
        point = points.pop(point_id, None)
        text = point.find(f"{_DGM}t") if point is not None else None
        if text is not None:
            for p in text.findall(qn("a:p")):
                yield _Paragraph(p, cast(Any, _SmartArtText(data_part)))

    document_ids = [point_id for point_id, pt in points.items() if pt.get("type") == "doc"]
    stack = [(cxn, 0) for point_id in document_ids for cxn in connections.pop(point_id, [])]
    while stack:
        cxn, level = stack.pop()
        for attribute, point_level in (
            ("parTransId", level),
            ("destId", level),
            ("sibTransId", level + 1),
        ):
            for paragraph in iter_point_paragraphs(cxn.get(attribute)):
                yield paragraph, point_level
        stack.extend((child, level + 1) for child in connections.pop(cxn.get("destId"), []))


class _GroupTransform(NamedTuple):
    """Parsed `a:xfrm` geometry for a `p:grpSp` group shape."""

    off_x: int
    off_y: int
    ext_cx: int
    ext_cy: int
    ch_off_x: int
    ch_off_y: int
    ch_ext_cx: int
    ch_ext_cy: int
    rotation: float
    flip_h: bool
    flip_v: bool


_QUARTER_TURN_COS_SIN: dict[float, tuple[float, float]] = {
    0.0: (1.0, 0.0),
    90.0: (0.0, 1.0),
    180.0: (-1.0, 0.0),
    270.0: (0.0, -1.0),
}
_AXIS_ALIGNED_EMU_TOL = 1.0
_UNIFORM_SCALE_REL_TOL = 1e-3


def _is_uniform_scale(scale_x: float, scale_y: float) -> bool:
    """True when `scale_x` and `scale_y` are close enough to treat scaling as uniform."""
    return math.isclose(scale_x, scale_y, rel_tol=_UNIFORM_SCALE_REL_TOL)


def _parse_xml_bool(value: str | None) -> bool | None:
    """Parse an XML Schema boolean (`1`/`true`/`0`/`false`), returning `None` if malformed."""
    if value is None:
        return False
    stripped = value.strip(" \t\r\n")
    if stripped in ("1", "true"):
        return True
    if stripped in ("0", "false"):
        return False
    return None


def _group_transform(group: Any) -> _GroupTransform | None:
    """The `a:xfrm` values of `group` as a `_GroupTransform`.

    A group shape's `a:off`/`a:ext` position it on its parent while its `a:chOff`/`a:chExt` define
    the coordinate system of the shapes it contains, with optional center `flipH`/`flipV` and
    clockwise `rot` (in 60,000ths of a degree). Returns `None` when any required value is missing
    or malformed, the child coordinate system has no area, or the group extent is negative.
    """
    grpSpPr = group.find(qn("p:grpSpPr"))
    xfrm = grpSpPr.find(qn("a:xfrm")) if grpSpPr is not None else None
    if xfrm is None:
        return None
    flip_h = _parse_xml_bool(xfrm.get("flipH"))
    flip_v = _parse_xml_bool(xfrm.get("flipV"))
    if flip_h is None or flip_v is None:
        return None
    off = xfrm.find(qn("a:off"))
    ext = xfrm.find(qn("a:ext"))
    chOff = xfrm.find(qn("a:chOff"))
    chExt = xfrm.find(qn("a:chExt"))
    if off is None or ext is None or chOff is None or chExt is None:
        return None
    try:
        off_x, off_y = int(off.get("x")), int(off.get("y"))
        ext_cx, ext_cy = int(ext.get("cx")), int(ext.get("cy"))
        ch_off_x, ch_off_y = int(chOff.get("x")), int(chOff.get("y"))
        ch_ext_cx, ch_ext_cy = int(chExt.get("cx")), int(chExt.get("cy"))
        rot_attr = xfrm.get("rot")
        rotation = (
            0.0 if rot_attr is None else (int(rot_attr.strip(" \t\r\n")) % (360 * 60000)) / 60000.0
        )
    except (TypeError, ValueError):
        return None
    if ch_ext_cx <= 0 or ch_ext_cy <= 0 or ext_cx < 0 or ext_cy < 0:
        return None
    return _GroupTransform(
        off_x,
        off_y,
        ext_cx,
        ext_cy,
        ch_off_x,
        ch_off_y,
        ch_ext_cx,
        ch_ext_cy,
        rotation,
        flip_h,
        flip_v,
    )


def _apply_group_transform(x: float, y: float, transform: _GroupTransform) -> tuple[float, float]:
    """Map `(x, y)` from `transform`'s child coordinates to parent coordinates (`T_rf * T_st`)."""
    mapped_x = transform.off_x + (x - transform.ch_off_x) * (transform.ext_cx / transform.ch_ext_cx)
    mapped_y = transform.off_y + (y - transform.ch_off_y) * (transform.ext_cy / transform.ch_ext_cy)
    if not (transform.flip_h or transform.flip_v or transform.rotation):
        return mapped_x, mapped_y
    center_x = transform.off_x + transform.ext_cx / 2
    center_y = transform.off_y + transform.ext_cy / 2
    dx = -(mapped_x - center_x) if transform.flip_h else mapped_x - center_x
    dy = -(mapped_y - center_y) if transform.flip_v else mapped_y - center_y
    if transform.rotation:
        cos, sin = _QUARTER_TURN_COS_SIN.get(transform.rotation) or (
            math.cos(math.radians(transform.rotation)),
            math.sin(math.radians(transform.rotation)),
        )
        dx, dy = dx * cos - dy * sin, dx * sin + dy * cos
    return center_x + dx, center_y + dy


def _unwrap_alternate_content(shape_tree: Any, smart_art: Container[Any]) -> None:
    """Replace each `mc:AlternateContent` in `shape_tree` with the shapes it stands for.

    PowerPoint wraps a shape this way when it uses a newer feature, for example a text box or title
    that contains an equation. python-pptx does not look inside the wrapper, so it does not see the
    shape at all. `mc:Choice` holds the shape as authored and `mc:Fallback` a substitute for older
    applications, usually a picture of the shape. Only that picture is used, and only when the
    choice has no text or chart, like an ink drawing or a 3D model.

    The text of SmartArt is in another part, so it is read first. `smart_art` holds the
    `p:graphicFrame` elements that turned out to have text.

    Ink (`p:contentPart`) is removed because python-pptx lists it as a shape but cannot read its
    position.
    """
    for child in list(shape_tree):
        if child.tag == qn("p:contentPart"):
            shape_tree.remove(child)
        elif child.tag == qn("p:grpSp"):
            _unwrap_alternate_content(child, smart_art)
        elif child.tag == qn("ve:AlternateContent"):
            choice = next(
                (c for c in child.findall(qn("ve:Choice")) if _has_content(c, smart_art)), None
            )
            if choice is not None:
                _unwrap_alternate_content(choice, smart_art)
                shapes = list(choice)
            else:
                shapes = child.findall(f"{qn('ve:Fallback')}/{qn('p:pic')}")
            for shape in shapes:
                child.addprevious(shape)
            shape_tree.remove(child)


def _has_content(shape_tree: Any, smart_art: Container[Any]) -> bool:
    """True when a shape in `shape_tree` has text, a chart or SmartArt with text."""
    return _has_text_or_chart(shape_tree) or any(
        frame in smart_art for frame in shape_tree.iter(qn("p:graphicFrame"))
    )


def _has_text_or_chart(shape_tree: Any) -> bool:
    return shape_tree.find(f".//{qn('c:chart')}") is not None or any(
        (t.text or "").strip() for t in shape_tree.iter(qn("a:t"))
    )


def register_picture_partitioner(picture_partitioner: AbstractPicturePartitioner) -> None:
    """Specify a pluggable sub-partitioner to be used for partitioning PPTX images."""
    PptxPartitionerOptions.register_picture_partitioner(picture_partitioner)


# ================================================================================================
# PPTX DOMAIN MODEL DEFINITIONS
# ================================================================================================


class AbstractPicturePartitioner(Protocol):
    """Defines the interface for a pluggable sub-partitioner for PPTX Picture objects.

    A PPTX Picture object generally contains an image (e.g. JPG, PNG) but can also contain other
    media types like a video or sound file. The interface classmethod generates zero-or-more
    elements from the specified Picture object. If the media in the picture object is not supported
    then it will silently return without generating any elements.
    """

    @classmethod
    def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
        """Generate document elements derived from `picture`, a PPTX Picture shape."""
        ...


# ================================================================================================
# PARTITIONER
# ================================================================================================


@partition_runtime_telemetry("pptx")
@apply_metadata(FileType.PPTX)
@add_chunking_strategy
def partition_pptx(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    include_page_breaks: bool = True,
    include_image_alt_text: bool = False,
    include_slide_notes: bool | None = None,
    include_hidden_slides: bool = True,
    include_chart_data: bool = True,
    include_off_slide_shapes: bool = False,
    include_coordinates: bool = False,
    infer_table_structure: bool = True,
    starting_page_number: int = 1,
    strategy: str = PartitionStrategy.FAST,
    **kwargs: Any,
) -> list[Element]:
    """Partition PowerPoint document in .pptx format into its document elements.

    External click hyperlinks in titles, body paragraphs and table cells are retained,
    with character offsets into the emitted element text. Internal slide actions remain text.

    Each paragraph of a SmartArt graphic becomes a `ListItem`, in the order of its text pane.
    SmartArt output is limited per presentation to 100,000 paragraphs and 12 million text
    characters. Text past the limit and malformed graphics are skipped with a warning while other
    slide content is retained.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    include_page_breaks
        If True, includes a PageBreak element between slides
    include_image_alt_text
        If True, the default picture partitioner emits authored image titles/descriptions as
        Image elements without OCR. Registered picture partitioners keep control of their output.
    include_slide_notes
        If True, includes the slide notes as element
    include_hidden_slides
        If False, skip slides marked hidden, including their notes and pictures. Page numbers
        retain the original slide positions, including any starting_page_number offset.
        Defaults to True to retain content from all slides.
    include_chart_data
        If True, include chart titles and cached category-chart data as tables. Chart output is
        limited per presentation to 100,000 cells, 300,000 scanned points and 2 million text
        characters including titles and repeated labels. Oversized or malformed chart content
        is skipped with a warning while other slide content is retained. Category labels,
        series names and raw numeric values are read from the presentation; external workbooks
        are not opened. XY/scatter and bubble data are not interpreted as category tables.
    include_off_slide_shapes
        If True, also include text from shapes that are mostly outside the slide.
    include_coordinates
        Include each shape's enclosing rectangle in points, with the slide's bottom-left as
        origin. Paragraphs share their containing shape's bounds. Unsupported rotated/flipped
        group transforms omit coordinates; slide notes and page breaks have no shape bounds.
    infer_table_structure
        If True, any Table elements that are extracted will also have a metadata field
        named "text_as_html" where the table's text content is rendered into an html string.
        I.e., rows and cells are preserved.
        Whether True or False, the "text" field is always present in any Table element
        and is the text content of the table (no structure).
    starting_page_number
        Indicates what page number should be assigned to the first slide in the presentation.
        This information will be reflected in elements' metadata and can be be especially
        useful when partitioning a document that is part of a larger document.
    """
    opts = PptxPartitionerOptions(
        file=file,
        file_path=filename,
        include_page_breaks=include_page_breaks,
        include_image_alt_text=include_image_alt_text,
        include_slide_notes=include_slide_notes,
        include_hidden_slides=include_hidden_slides,
        include_chart_data=include_chart_data,
        include_off_slide_shapes=include_off_slide_shapes,
        include_coordinates=include_coordinates,
        infer_table_structure=infer_table_structure,
        strategy=strategy,
        starting_page_number=starting_page_number,
    )

    return list(_PptxPartitioner.iter_presentation_elements(opts))


class _PptxPartitioner:
    """Provides `.partition()` for PowerPoint 2007+ (.pptx) files."""

    def __init__(self, opts: PptxPartitionerOptions):
        self._opts = opts
        self._chart_budget = _ChartBudget()
        self._chart_parts: dict[object, list[_ChartOutput]] = {}
        self._smart_art_budget = _SmartArtBudget()
        self._smart_art_parts: dict[Part, list[tuple[str, ElementMetadata]]] = {}
        self._off_slide_smart_art_parts: dict[Part, bool] = {}
        # -- for each `p:graphicFrame` on the current slide that has SmartArt with text, the
        # -- paragraphs to output, which is none when it is off the slide --
        self._smart_art: dict[Any, list[tuple[str, ElementMetadata]]] = {}

    @classmethod
    def iter_presentation_elements(cls, opts: PptxPartitionerOptions) -> Iterator[Element]:
        """Partition MS Word documents (.docx format) into its document elements."""
        return cls(opts)._iter_presentation_elements()

    def _iter_presentation_elements(self) -> Iterator[Element]:
        """Generate each document-element in presentation in document order."""
        # -- This implementation composes a collection of iterators into a "combined" iterator
        # -- return value using `yield from`. You can think of the return value as an Element
        # -- stream and each `yield from` as "add elements found by this function to the stream".
        # -- This is functionally analogous to declaring `elements: List[Element] = []` at the top
        # -- and using `elements.extend()` for the results of each of the function calls, but is
        # -- more perfomant, uses less memory (avoids producing and then garbage-collecting all
        # -- those small lists), is more flexible for later iterator operations like filter,
        # -- chain, map, etc. and is perhaps more elegant and simpler to read once you have the
        # -- concept of what it's doing. You can see the same pattern repeating in the "sub"
        # -- functions like `._iter_shape_elements()` where the "just return when done"
        # -- characteristic of a generator avoids repeated code to form interim results into lists.

        previous_page: int | None = None
        for slide in self._presentation.slides:
            page_breaks = list(self._opts.increment_page_number())
            if not self._opts.include_hidden_slides and slide._element.get("show", "true").strip(
                " \t\r\n"
            ) in ("0", "false"):
                continue
            if previous_page is not None:
                for page_break in page_breaks:
                    page_break.metadata.page_number = previous_page
                    yield page_break
            previous_page = self._opts.page_number
            yield from self._iter_maybe_slide_notes(slide)

            self._read_smart_art(slide)
            _unwrap_alternate_content(slide.shapes._spTree, self._smart_art)
            title_shape, shapes = self._order_shapes(slide)

            for shape in shapes:
                elements: Iterator[Element]
                if shape.has_table:
                    assert isinstance(shape, GraphicFrame)
                    elements = self._iter_table_element(shape)
                elif shape.has_chart:
                    assert isinstance(shape, GraphicFrame)
                    elements = self._iter_chart_elements(shape)
                elif isinstance(shape, GraphicFrame):
                    elements = self._iter_smart_art_elements(shape)
                elif shape.has_text_frame:
                    assert isinstance(shape, Shape)
                    if shape == title_shape:
                        elements = self._iter_title_shape_element(shape)
                    else:
                        elements = self._iter_shape_elements(shape)
                elif isinstance(shape, Picture):
                    elements = self._iter_picture_elements(shape)
                else:
                    continue

                for element in elements:
                    if self._opts.include_coordinates and element.metadata.coordinates is None:
                        try:
                            element.metadata.coordinates = self._shape_coordinates(shape)
                        except (ValueError, ArithmeticError, PythonPptxError):
                            # Geometry is optional. Preserve otherwise extractable content.
                            element.metadata.coordinates = None
                    yield element

    def _shape_coordinates(self, shape: BaseShape) -> CoordinatesMetadata | None:
        """Map the shape's corners into slide points, including nested group scaling."""
        left, top, width, height = shape.left, shape.top, shape.width, shape.height
        slide_width, slide_height = self._presentation.slide_width, self._presentation.slide_height
        if (
            left is None
            or top is None
            or width is None
            or height is None
            or slide_width is None
            or slide_height is None
        ):
            return None
        scale_x = scale_y = 1.0
        node = shape._element
        while (parent := node.getparent()) is not None and parent.tag == qn("p:grpSp"):
            t = _group_transform(parent)
            if t is None or t.rotation or t.flip_h or t.flip_v:
                return None
            sx, sy = t.ext_cx / t.ch_ext_cx, t.ext_cy / t.ch_ext_cy
            left = t.off_x + (left - t.ch_off_x) * sx
            top = t.off_y + (top - t.ch_off_y) * sy
            width, height = width * sx, height * sy
            scale_x, scale_y = scale_x * sx, scale_y * sy
            node = parent
        # A placeholder can inherit the complete transform from its layout or master.
        source = shape
        while source is not None and source.is_placeholder and source._element.xfrm is None:
            source = getattr(source, "_base_placeholder", None)
        rotation = source.rotation if source is not None else 0.0
        if rotation % 180 and not _is_uniform_scale(scale_x, scale_y):
            return None
        # Apply the child's rotation in slide space, after scaling its local bounds.
        angle = math.radians(rotation)
        cos, sin = math.cos(angle), math.sin(angle)
        center_x, center_y = left + width / 2, top + height / 2
        points = [
            (center_x + x * cos - y * sin, center_y + x * sin + y * cos)
            for x in (-width / 2, width / 2)
            for y in (-height / 2, height / 2)
        ]
        # Office coordinates are EMUs, with 12,700 EMUs per typographic point.
        x0, x1 = min(x for x, _ in points) / 12700, max(x for x, _ in points) / 12700
        y0 = (slide_height - min(y for _, y in points)) / 12700
        y1 = (slide_height - max(y for _, y in points)) / 12700
        return CoordinatesMetadata(
            points=((x0, y0), (x0, y1), (x1, y1), (x1, y0)),
            system=PointSpace(width=slide_width / 12700, height=slide_height / 12700),
        )

    def _iter_chart_elements(self, shape: GraphicFrame) -> Iterator[Element]:
        """Read chart titles and category data from the chart's local cache."""
        if not self._opts.include_chart_data or self._shape_is_off_slide(shape):
            return
        try:
            chart = shape.chart
            part = chart.part
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, PythonPptxError):
            logger.warning("Skipping malformed PPTX chart")
            return

        # Cache content only. Each frame needs its own slide metadata and output charge.
        if part not in self._chart_parts:
            self._chart_parts[part] = list(self._read_chart_part(chart))
        for item in self._chart_parts[part]:
            budget = self._chart_budget
            if item.cells > budget.cells or item.chars > budget.chars:
                budget.warn()
                continue
            try:
                element: Element
                if item.cells:
                    metadata = self._opts.table_metadata(
                        item.html if self._opts.infer_table_structure else None
                    )
                    element = Table(
                        text=item.text, metadata=metadata, detection_origin=DETECTION_ORIGIN
                    )
                else:
                    element = Title(
                        text=item.text,
                        metadata=self._opts.text_metadata(category_depth=1),
                        detection_origin=DETECTION_ORIGIN,
                    )
            except (TypeError, ValueError, NotImplementedError, PythonPptxError, IndexError):
                logger.warning("Skipping unsupported PPTX chart plot")
                continue
            budget.cells -= item.cells
            budget.chars -= item.chars
            yield element

    def _read_chart_part(self, chart: Any) -> Iterator[_ChartOutput]:
        """Bound cached output by available space without charging rejected plots."""
        remaining = copy(self._chart_budget)
        try:
            if chart.has_title:
                chart_title = chart.chart_title
                title = (
                    _break_lines(chart_title.text_frame.text)
                    if chart_title.has_text_frame
                    else _chart_cached_text(chart_title._element.find(qn("c:tx")))
                ).strip()
                if title:
                    try:
                        remaining.charge(title)
                    except _ChartLimit:
                        self._chart_budget.warn()
                    else:
                        cost = self._chart_budget.chars - remaining.chars
                        yield _ChartOutput(title, None, 0, cost)
            area = chart._chartSpace.find(f"{qn('c:chart')}/{qn('c:plotArea')}")
            if area is None:
                raise ValueError("missing plot area")
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, PythonPptxError):
            logger.warning("Skipping malformed PPTX chart")
            return

        for plot in area:
            if not isinstance(plot.tag, str) or not plot.tag.endswith("Chart"):
                continue
            if plot.tag in (qn("c:scatterChart"), qn("c:bubbleChart")):
                continue
            if plot.tag in (qn("c:surfaceChart"), qn("c:surface3DChart")):
                logger.warning("Skipping unsupported PPTX chart plot")
                continue
            trial = copy(remaining)
            try:
                rows = _chart_plot_rows(plot, trial)
                if not rows:
                    continue
                html_table = HtmlTable.from_html_text(htmlify_matrix_of_cell_texts(rows))
                item = _ChartOutput(
                    html_table.text,
                    html_table.html if self._opts.infer_table_structure else None,
                    remaining.cells - trial.cells,
                    remaining.chars - trial.chars,
                )
            except _ChartLimit:
                self._chart_budget.warn()
                continue
            except (TypeError, ValueError, NotImplementedError, PythonPptxError, IndexError):
                logger.warning("Skipping unsupported PPTX chart plot")
                continue
            finally:
                # A rejected plot still required a scan, but produced no cells or text.
                self._chart_budget.points = remaining.points = trial.points
            remaining = trial
            yield item

    def _is_bulleted_paragraph(self, paragraph: _Paragraph) -> bool:
        """True when `paragraph` has a bullet-charcter prefix.

        Bullet characters in the openxml schema are represented by buChar.
        """
        # -- True when XPath returns a non-empty list (nodeset) --
        return bool(paragraph._p.xpath("./a:pPr/a:buChar"))

    def _iter_maybe_slide_notes(self, slide: Slide) -> Iterator[NarrativeText]:
        """Generate zero-or-one NarrativeText element for the slide-notes."""
        # -- only emit slide-notes elements when enabled --
        if not self._opts.include_slide_notes:
            return

        # -- not all slides have a notes slide --
        if not slide.has_notes_slide:
            return

        notes_slide = slide.notes_slide
        notes_text_frame = notes_slide.notes_text_frame

        # -- not all notes slides have a text-frame (it's created on first use) --
        if not notes_text_frame:
            return
        notes_text = _break_lines(notes_text_frame.text).strip()

        # -- not all notes text-frams contain text (if it's all deleted the text-frame remains) --
        if not notes_text:
            return

        yield NarrativeText(
            text=notes_text, metadata=self._opts.text_metadata(), detection_origin=DETECTION_ORIGIN
        )

    def _iter_picture_elements(self, picture: Picture) -> Iterator[Element]:
        """Generate elements derived from the image in `picture`."""
        if self._opts.include_image_alt_text and self._shape_is_off_slide(picture):
            return
        # -- delegate this job to the pluggable Picture partitioner --
        PicturePartitionerCls = self._opts.picture_partitioner
        yield from PicturePartitionerCls.iter_elements(picture, self._opts)

    def _iter_shape_elements(self, shape: Shape) -> Iterator[Element]:
        """Generate Text or subtype element for each paragraph in `shape`."""
        if self._shape_is_off_slide(shape):
            return

        for paragraph in shape.text_frame.paragraphs:
            text = _break_lines(paragraph.text)
            if text.strip() == "":
                continue

            level = paragraph.level or 0
            metadata = self._paragraph_metadata(paragraph, category_depth=level)

            if self._is_bulleted_paragraph(paragraph):
                yield ListItem(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)
            elif is_email_address(text):
                yield EmailAddress(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)
            elif is_possible_narrative_text(text):
                yield NarrativeText(
                    text=text,
                    metadata=metadata,
                    detection_origin=DETECTION_ORIGIN,
                )
            elif is_possible_title(text):
                # If text is a title but not the title shape increment the category depth)
                metadata.category_depth = level + 1
                yield Title(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)
            else:
                yield Text(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)

    def _read_smart_art(self, slide: Slide) -> None:
        """Read the SmartArt on `slide` in the order of the output, as far as the budget allows.

        An `mc:Choice` that has only SmartArt is not used when none of that gives text. So nothing
        in the next choice is read until everything in the one before it is known to give none.
        The choices are versions of the same shape. If the next one happens to be higher up on the
        slide, it is still read only then.
        """
        self._smart_art = {}
        shape_tree = slide.shapes._spTree
        indexes = {frame: i for i, frame in enumerate(shape_tree.iter(qn("p:graphicFrame")))}
        # -- (top, left, index, frame) of the graphics to read --
        queue: list[tuple[int, int, int, Any]] = []
        unread: Counter[Any] = Counter()
        # -- the choices to try after a choice that has given no text so far --
        next_choices: dict[Any, Iterator[Any]] = {}

        def add_graphics(shapes: Any) -> None:
            for shape in list(shapes):
                if shape.tag == qn("p:grpSp"):
                    add_graphics(shape)
                elif shape.tag == qn("ve:AlternateContent"):
                    add_first_choice(iter(shape.findall(qn("ve:Choice"))))
                elif shape in indexes and shape.find(f".//{_DGM}relIds") is not None:
                    try:
                        position = shape.y or 0, shape.x or 0
                    except (KeyError, OverflowError, ValueError, PythonPptxError):
                        logger.warning("Skipping malformed PPTX SmartArt")
                        # -- removed because the shapes are also ordered by their position --
                        shapes.remove(shape)
                        continue
                    heappush(queue, (*position, indexes[shape], shape))
                    unread.update(shape.iterancestors(qn("ve:Choice")))

        def add_first_choice(choices: Iterator[Any]) -> None:
            for choice in choices:
                add_graphics(choice)
                if _has_text_or_chart(choice):
                    return
                if unread[choice]:
                    next_choices[choice] = choices
                    return

        add_graphics(shape_tree)
        while queue:
            frame = heappop(queue)[-1]
            choices = list(frame.iterancestors(qn("ve:Choice")))
            is_undecided = any(choice in next_choices for choice in choices)
            self._read_smart_art_frame(GraphicFrame(frame, slide.shapes), is_undecided)
            for choice in choices:
                unread[choice] -= 1
                if frame in self._smart_art:
                    next_choices.pop(choice, None)
                elif not unread[choice] and choice in next_choices:
                    add_first_choice(next_choices.pop(choice))

    def _read_smart_art_frame(self, graphfrm: GraphicFrame, is_undecided: bool) -> None:
        """Add the SmartArt in `graphfrm` to `self._smart_art` when it has text that fits.

        SmartArt that is off the slide is not in the output, so its text is not counted or kept, and
        what is left of the budget makes no difference. Whether it has any text only matters while
        it `is_undecided` if the `mc:Choice` it is in is used.
        """
        frame = graphfrm._element
        budget = self._smart_art_budget
        parts, off_slide_parts = self._smart_art_parts, self._off_slide_smart_art_parts
        try:
            off_slide = self._shape_is_off_slide(graphfrm)
            if off_slide and not is_undecided:
                return
            if not off_slide and budget.is_spent:
                budget.warn()
                return
            data_part = graphfrm.part.related_part(frame.find(f".//{_DGM}relIds").get(qn("r:dm")))
            # -- a part is not read again for the same purpose, also when reading it fails --
            if off_slide and data_part not in off_slide_parts:
                off_slide_parts[data_part] = False
                off_slide_parts[data_part] = any(
                    paragraph.text.strip() for paragraph, _ in _iter_smart_art_paragraphs(data_part)
                )
            elif not off_slide and data_part not in parts:
                parts[data_part] = []
                parts[data_part] = list(self._iter_smart_art_text(data_part))
        except (KeyError, OverflowError, ValueError, etree.LxmlError, PythonPptxError):
            logger.warning("Skipping malformed PPTX SmartArt")
            return

        if off_slide:
            if off_slide_parts[data_part]:
                self._smart_art[frame] = []
            return
        for text, metadata in parts[data_part]:
            if not budget.charge(text):
                budget.warn()
                return
            self._smart_art.setdefault(frame, []).append((text, metadata))

    def _iter_smart_art_text(self, data_part: Part) -> Iterator[tuple[str, ElementMetadata]]:
        """Generate the text and metadata of each paragraph of SmartArt that has text.

        Stops at the first paragraph that no longer fits in what is left of the budget, which never
        grows, so that paragraph will not fit later either.
        """
        remaining = copy(self._smart_art_budget)
        for paragraph, level in _iter_smart_art_paragraphs(data_part):
            text = _break_lines(paragraph.text)
            if not text.strip():
                continue
            if not remaining.charge(text):
                self._smart_art_budget.warn()
                return
            yield text, self._paragraph_metadata(paragraph, category_depth=level)

    def _iter_smart_art_elements(self, graphfrm: GraphicFrame) -> Iterator[ListItem]:
        """Generate a ListItem for each paragraph when `graphfrm` holds a SmartArt graphic."""
        for text, metadata in self._smart_art.get(graphfrm._element, []):
            # -- a graphic is read once, but the same one can be on several slides --
            metadata = deepcopy(metadata)
            metadata.page_number = self._opts.page_number
            yield ListItem(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)

    def _iter_table_element(self, graphfrm: GraphicFrame) -> Iterator[Table]:
        """Generate zero-or-one Table element for the table in `shape`.

        An empty table does not produce an element.
        """
        table = graphfrm.table
        # Covered grid cells can retain their own text, even when the merge origin is empty.
        # Read every cell in row order for plain text. Only visible cells belong in the HTML.
        text = " ".join(" ".join(cell.text for cell in table.iter_cells()).split())
        if not text:
            return

        text_as_html = None
        if self._opts.infer_table_structure:
            rows = [
                [
                    (_break_lines(cell.text), cell.span_width, cell.span_height)
                    for cell in row.cells
                    if not cell.is_spanned
                ]
                for row in table.rows
            ]
            html_text = htmlify_matrix_of_spanned_cell_texts(rows)
            text_as_html = HtmlTable.from_html_text(html_text).html

        metadata = self._opts.table_metadata(text_as_html)
        self._set_links(metadata, self._table_links(graphfrm))
        yield Table(text=text, metadata=metadata, detection_origin=DETECTION_ORIGIN)

    def _iter_title_shape_element(self, shape: Shape) -> Iterator[Element]:
        """Generate Title element for each paragraph in title `shape`.

        Text is most likely a title, but in the rare case that the title shape was used
        for the slide body text, also check for bulleted paragraphs."""
        if self._shape_is_off_slide(shape):
            return

        depth = 0
        for paragraph in shape.text_frame.paragraphs:
            text = _break_lines(paragraph.text)
            if text.strip() == "":
                continue

            if self._is_bulleted_paragraph(paragraph):
                bullet_depth = paragraph.level or 0
                yield ListItem(
                    text=text,
                    metadata=self._paragraph_metadata(paragraph, category_depth=bullet_depth),
                    detection_origin=DETECTION_ORIGIN,
                )
            elif is_email_address(text):
                yield EmailAddress(
                    text=text,
                    metadata=self._paragraph_metadata(paragraph, category_depth=depth),
                    detection_origin=DETECTION_ORIGIN,
                )
            else:
                # increment the category depth by the paragraph increment in the shape
                yield Title(
                    text=text,
                    metadata=self._paragraph_metadata(paragraph, category_depth=depth),
                    detection_origin=DETECTION_ORIGIN,
                )
                depth += 1  # Cannot enumerate because we want to skip empty paragraphs

    def _paragraph_metadata(self, paragraph: _Paragraph, category_depth: int) -> ElementMetadata:
        """Record bold and italic text and align external click links to the emitted text.

        Walk the same runs, fields and breaks used by `paragraph.text`. Looking for a run's
        visible text in the paragraph would misplace repeated labels and skip field/break offsets.
        Adjacent runs sharing a target form one link even when their formatting differs.
        """
        metadata = self._opts.text_metadata(category_depth=category_depth)
        contents: list[str] = []
        tags: list[str] = []
        for run in paragraph.runs:
            text = _break_lines(run.text).strip()
            if not text:
                continue
            for attribute, tag in (("bold", "b"), ("italic", "i")):
                emphasized = getattr(run.font, attribute)
                if emphasized is None:
                    emphasized = getattr(paragraph.font, attribute)
                if emphasized:
                    contents.append(text)
                    tags.append(tag)
        metadata.emphasized_text_contents = contents or None
        metadata.emphasized_text_tags = tags or None

        self._set_links(metadata, self._paragraph_links(paragraph))
        return metadata

    @staticmethod
    def _paragraph_links(paragraph: _Paragraph) -> list[Link]:
        links: list[Link] = []
        offset = 0
        active_url: str | None = None
        active_start = 0
        active_parts: list[str] = []

        for item in paragraph._p.content_children:
            text = _break_lines(item.text)
            if not text:
                continue
            rPr = item.find(qn("a:rPr"))
            hlink = rPr.find(qn("a:hlinkClick")) if rPr is not None else None
            # An external relationship may launch a program instead of navigating to a link.
            rel_id = None
            if hlink is not None:
                action = hlink.get("action", "").partition("?")[0]
                if action in ("", "ppaction://hlinkfile", "ppaction://hlinkpres"):
                    rel_id = hlink.get(qn("r:id"))
            rel = paragraph.part.rels.get(rel_id) if rel_id else None
            url = (
                rel.target_ref
                if rel is not None and rel.is_external and rel.reltype == RT.HYPERLINK
                else None
            )
            if url != active_url:
                if active_url:
                    links.append(
                        Link(text="".join(active_parts), url=active_url, start_index=active_start)
                    )
                active_url, active_start, active_parts = url, offset, []
            if url:
                active_parts.append(text)
            offset += len(text)

        if active_url:
            links.append(Link(text="".join(active_parts), url=active_url, start_index=active_start))
        return links

    def _table_links(self, graphfrm: GraphicFrame) -> list[Link]:
        """Map cell links into the whitespace-normalized plain text of the table."""
        if next(graphfrm.element.iter(qn("a:hlinkClick")), None) is None:
            return []

        links: list[Link] = []
        offset = 0
        for cell in graphfrm.table.iter_cells():
            for paragraph in cell.text_frame.paragraphs:
                # Index the first visible character of each linked run group.
                starts: dict[int, Link] = {}
                for link in self._paragraph_links(paragraph):
                    label = link["text"] or ""
                    if label.strip():
                        start = link["start_index"] + len(label) - len(label.lstrip())
                        starts[start] = link

                # As in " ".join(...split()), each gap between words, paragraphs
                # or cells contributes one space, never a leading/trailing one.
                space = True
                for index, char in enumerate(paragraph.text):
                    if char.isspace():
                        space = True
                        continue
                    if space and offset:
                        offset += 1
                    space = False
                    if index in starts:
                        link = starts[index]
                        text = " ".join((link["text"] or "").split())
                        links.append(Link(text=text, url=link["url"], start_index=offset))
                    offset += 1
        return links

    @staticmethod
    def _set_links(metadata: ElementMetadata, links: list[Link]) -> None:
        if links:
            metadata.links = links
            metadata.link_texts = [link["text"] or "" for link in links]
            metadata.link_urls = [link["url"] for link in links]
            metadata.link_start_indexes = [link["start_index"] for link in links]

    def _order_shapes(self, slide: Slide) -> tuple[Shape | None, Sequence[BaseShape]]:
        """Orders the shapes on `slide` from top to bottom and left to right.

        Returns the title shape if it exists and the ordered shapes."""

        def iter_shapes(shapes: _BaseGroupShapes) -> Iterator[BaseShape]:
            for shape in shapes:
                if isinstance(shape, GroupShape):
                    yield from iter_shapes(shape.shapes)
                else:
                    yield shape

        def sort_key(shape: BaseShape) -> tuple[int, int]:
            return shape.top or 0, shape.left or 0

        return slide.shapes.title, sorted(iter_shapes(slide.shapes), key=sort_key)

    @cached_property
    def _presentation(self) -> Presentation:
        """The python-pptx `Presentation` object loaded from the provided source file."""
        return pptx.Presentation(self._opts.pptx_file)

    def _point_is_on_slide(self, x: float, y: float) -> bool:
        """True when `(x, y)` lies on the slide (or in the non-negative quadrant if unsized)."""
        slide_width = self._presentation.slide_width
        slide_height = self._presentation.slide_height
        if slide_width is None or slide_height is None:
            return x >= 0 and y >= 0
        return 0 <= x <= slide_width and 0 <= y <= slide_height

    def _box_is_mostly_on_slide(self, left: float, top: float, width: float, height: float) -> bool:
        """True when at least half of `(left, top, width, height)` overlaps the slide."""
        slide_width = self._presentation.slide_width
        slide_height = self._presentation.slide_height
        if slide_width is None or slide_height is None:
            return left >= 0 and top >= 0
        visible_width = max(0.0, min(left + width, slide_width) - max(left, 0.0))
        visible_height = max(0.0, min(top + height, slide_height) - max(top, 0.0))
        return visible_width * visible_height >= 0.5 * width * height

    def _shape_is_off_slide(self, shape: BaseShape) -> bool:
        # NOTE(robinson) - avoid processing shapes that are not on the actual slide
        if self._opts.include_off_slide_shapes:
            return False
        left, top, width, height = self._shape_slide_box(shape)
        # -- a shape with no position is placed at the top-left of the slide, so it is on-slide --
        if left is None or top is None:
            return False
        # -- a zero-area shape is on-slide when its origin is --
        if not width or not height:
            return not self._point_is_on_slide(left, top)
        return not self._box_is_mostly_on_slide(left, top, width, height)

    def _shape_slide_box(
        self, shape: BaseShape
    ) -> tuple[float | None, float | None, float | None, float | None]:
        """The bounding box of `shape` in slide coordinates.

        A shape inside a group shape is positioned in the group's child coordinate system
        (`a:chOff`/`a:chExt`), which the group's own `a:off`/`a:ext`, `flipH`/`flipV`, and `rot`
        map onto its parent. Walks up the group hierarchy and maps point/sizeless shapes by their
        origin, single-zero-dimension segments by both rotated endpoints (taking the minimum
        mapped corner when the result is horizontal or vertical, else an on-slide endpoint or a
        clamped on-slide point when the segment's bounding box is mostly on-slide), and
        positive-area shapes by their corners through each group. Falls back to the shape's own
        coordinates when any ancestor group does not provide a valid transform, or when net
        nonuniform scaling wraps a rotated leaf or rotated inner group, preserving the previous
        behavior for those order-sensitive cases.
        """
        shape_left = cast("int | None", shape.left)
        shape_top = cast("int | None", shape.top)
        shape_width = cast("int | None", shape.width)
        shape_height = cast("int | None", shape.height)
        if shape_left is None or shape_top is None:
            return shape_left, shape_top, shape_width, shape_height

        transforms: list[_GroupTransform] = []
        for parent in shape._element.iterancestors():
            # -- SmartArt is read before its wrapper is replaced, so skip that --
            if parent.tag in (qn("ve:Choice"), qn("ve:AlternateContent")):
                continue
            if parent.tag != qn("p:grpSp"):
                break
            transform = _group_transform(parent)
            if transform is None:
                return shape_left, shape_top, shape_width, shape_height
            transforms.append(transform)

        if not transforms:
            return shape_left, shape_top, shape_width, shape_height

        if (shape_width is not None and shape_width < 0) or (
            shape_height is not None and shape_height < 0
        ):
            return shape_left, shape_top, shape_width, shape_height

        is_point = (
            shape_width is None or shape_height is None or (shape_width == 0 and shape_height == 0)
        )
        rotation = 0.0 if is_point else shape.rotation
        normalized_rotation = rotation % 360.0
        has_rotation = abs(math.sin(math.radians(rotation))) >= 1e-9
        acc_scale_x, acc_scale_y = 1.0, 1.0
        for transform in transforms:
            acc_scale_x *= transform.ext_cx / transform.ch_ext_cx
            acc_scale_y *= transform.ext_cy / transform.ch_ext_cy
            if abs(math.sin(math.radians(transform.rotation))) >= 1e-9:
                if has_rotation and not _is_uniform_scale(acc_scale_x, acc_scale_y):
                    # -- nonuniform scaling and an inner rotation do not commute; keep the leaf's
                    # -- own box instead of one computed in an order the group transform does not
                    # -- follow --
                    return shape_left, shape_top, shape_width, shape_height
                has_rotation = True
                acc_scale_x, acc_scale_y = 1.0, 1.0
        if has_rotation and not _is_uniform_scale(acc_scale_x, acc_scale_y):
            return shape_left, shape_top, shape_width, shape_height

        if not shape_width or not shape_height:
            if (
                shape_width is None
                or shape_height is None
                or (shape_width == 0 and shape_height == 0)
            ):
                mapped_x, mapped_y = float(shape_left), float(shape_top)
                for transform in transforms:
                    mapped_x, mapped_y = _apply_group_transform(mapped_x, mapped_y, transform)
                return mapped_x, mapped_y, shape_width, shape_height

            if normalized_rotation:
                cos, sin = _QUARTER_TURN_COS_SIN.get(normalized_rotation) or (
                    math.cos(math.radians(normalized_rotation)),
                    math.sin(math.radians(normalized_rotation)),
                )
                center_x = shape_left + shape_width / 2
                center_y = shape_top + shape_height / 2
                half_width, half_height = shape_width / 2, shape_height / 2
                half_dx = half_width * cos - half_height * sin
                half_dy = half_width * sin + half_height * cos
                endpoints = [
                    (center_x - half_dx, center_y - half_dy),
                    (center_x + half_dx, center_y + half_dy),
                ]
            else:
                endpoints = [
                    (float(shape_left), float(shape_top)),
                    (float(shape_left + shape_width), float(shape_top + shape_height)),
                ]

            for transform in transforms:
                endpoints = [_apply_group_transform(x, y, transform) for x, y in endpoints]
            (x1, y1), (x2, y2) = endpoints
            if abs(x1 - x2) <= _AXIS_ALIGNED_EMU_TOL or abs(y1 - y2) <= _AXIS_ALIGNED_EMU_TOL:
                return min(x1, x2), min(y1, y2), shape_width, shape_height
            for x, y in endpoints:
                if self._point_is_on_slide(x, y):
                    return x, y, shape_width, shape_height
            left, top = min(x1, x2), min(y1, y2)
            width, height = max(x1, x2) - left, max(y1, y2) - top
            if self._box_is_mostly_on_slide(left, top, width, height):
                return max(left, 0.0), max(top, 0.0), shape_width, shape_height
            return x1, y1, shape_width, shape_height

        if normalized_rotation:
            cos, sin = _QUARTER_TURN_COS_SIN.get(normalized_rotation) or (
                math.cos(math.radians(normalized_rotation)),
                math.sin(math.radians(normalized_rotation)),
            )
            center_x = shape_left + shape_width / 2
            center_y = shape_top + shape_height / 2
            half_width, half_height = shape_width / 2, shape_height / 2
            corners = [
                (
                    center_x + sign_x * half_width * cos - sign_y * half_height * sin,
                    center_y + sign_x * half_width * sin + sign_y * half_height * cos,
                )
                for sign_x in (-1, 1)
                for sign_y in (-1, 1)
            ]
        else:
            corners = [
                (float(shape_left), float(shape_top)),
                (float(shape_left + shape_width), float(shape_top)),
                (float(shape_left), float(shape_top + shape_height)),
                (float(shape_left + shape_width), float(shape_top + shape_height)),
            ]

        for transform in transforms:
            corners = [_apply_group_transform(x, y, transform) for x, y in corners]

        mapped_xs = [x for x, _ in corners]
        mapped_ys = [y for _, y in corners]
        left, top = min(mapped_xs), min(mapped_ys)
        return left, top, max(mapped_xs) - left, max(mapped_ys) - top


class PptxPartitionerOptions:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    _PicturePartitionerCls = None
    """Sub-partitioner used to partition PPTX Picture (Image) shapes.

    This value has module lifetime and is updated by calling the `register_picture_partitioner()`
    function defined in this module. The value sent to `register_picture_partitioner()` must be a
    pluggable sub-partitioner implementing the `AbstractPicturePartitioner` interface. After
    registration, all picture shapes in subsequent PPTX documents will be partitioned by the
    specified picture sub-partitioner.
    """

    def __init__(
        self,
        *,
        file: IO[bytes] | None,
        file_path: str | None,
        include_page_breaks: bool,
        include_slide_notes: bool | None,
        include_hidden_slides: bool = True,
        include_chart_data: bool = True,
        include_off_slide_shapes: bool = False,
        include_coordinates: bool = False,
        infer_table_structure: bool,
        strategy: str,
        starting_page_number: int = 1,
        include_image_alt_text: bool = False,
    ):
        self._file = file
        self._file_path = file_path
        self._include_page_breaks = include_page_breaks
        self.include_image_alt_text = include_image_alt_text
        self._include_slide_notes = include_slide_notes
        self._include_hidden_slides = include_hidden_slides
        self._include_chart_data = include_chart_data
        self._include_off_slide_shapes = include_off_slide_shapes
        self._include_coordinates = include_coordinates
        self._infer_table_structure = infer_table_structure
        self._strategy = strategy
        # -- options object maintains page-number state --
        self._starting_page_number = starting_page_number
        self._page_counter = starting_page_number - 1

    @classmethod
    def register_picture_partitioner(cls, picture_partitioner: AbstractPicturePartitioner):
        """Specify a pluggable sub-partitioner to be used for partitioning PPTX images."""
        cls._PicturePartitionerCls = picture_partitioner

    @cached_property
    def include_page_breaks(self) -> bool:
        """When True, include `PageBreak` elements in element-stream.

        Note that regardless of this setting, page-breaks are detected, and page-number is tracked
        and included in element metadata. Only the presence of distinct `PageBreak` elements (which
        contain no text) in the element stream is affected.
        """
        return self._include_page_breaks

    @cached_property
    def include_slide_notes(self) -> bool:
        """When True, also partition any text found in slide notes as part of each slide."""
        return False if self._include_slide_notes is None else self._include_slide_notes

    @cached_property
    def include_hidden_slides(self) -> bool:
        """When True, include slides marked hidden in the presentation."""
        return self._include_hidden_slides

    @cached_property
    def include_coordinates(self) -> bool:
        """Whether to add point-space shape bounds to emitted elements."""
        return self._include_coordinates

    @cached_property
    def include_chart_data(self) -> bool:
        """When True, include chart titles and locally cached category data."""
        return self._include_chart_data

    @cached_property
    def include_off_slide_shapes(self) -> bool:
        """When True, include text from shapes that are mostly outside the slide."""
        return self._include_off_slide_shapes

    def increment_page_number(self) -> Iterator[PageBreak]:
        """Increment page-number by 1 and generate a PageBreak element if enabled."""
        self._page_counter += 1
        # -- no page-break before first page --
        if self._page_counter == self._starting_page_number:
            return
        # -- only emit page-breaks when enabled --
        if self._include_page_breaks:
            yield PageBreak(
                "",
                detection_origin=DETECTION_ORIGIN,
                metadata=ElementMetadata(
                    last_modified=self.last_modified, page_number=self.page_number - 1
                ),
            )

    @cached_property
    def infer_table_structure(self) -> bool:
        """True when partitioner should compute and apply `text_as_html` metadata for tables."""
        return self._infer_table_structure

    @cached_property
    def last_modified(self) -> str | None:
        """The best last-modified date available, None if no sources are available."""
        if not self._file_path:
            return None

        return (
            None if is_temp_file_path(self._file_path) else get_last_modified_date(self._file_path)
        )

    @cached_property
    def metadata_file_path(self) -> str | None:
        """The best available file-path for this document or `None` if unavailable."""
        return self._file_path

    @property
    def page_number(self) -> int:
        """The current page (slide) number."""
        return self._page_counter

    @cached_property
    def picture_partitioner(self) -> AbstractPicturePartitioner:
        """The sub-partitioner to use for PPTX Picture shapes."""
        # -- Note this value has partitioning-run scope. An instance of this options class is
        # -- instantiated once per partitioning run (each document can have different options).
        # -- Because this is a lazyproperty, it is computed only on the first reference. All
        # -- subsequent references during the same partitioning run will get the same value. This
        # -- ensures Picture shapes are processed consistently within a single document. The
        # -- intended use of `register_picture_partitioner()` is that it be called before processing
        # -- any documents, however there's no reason not to make the mechanism robust against
        # -- unintended use.
        return (
            _NullPicturePartitioner
            if self._PicturePartitionerCls is None
            else self._PicturePartitionerCls
        )

    @cached_property
    def pptx_file(self) -> str | IO[bytes]:
        """The PowerPoint document file to be partitioned.

        This is either a str path or a file-like object. `python-pptx` accepts either for opening a
        presentation file.
        """
        if self._file_path:
            return self._file_path

        if self._file:
            return rewind_if_spooled(self._file)

        raise ValueError(
            "No PPTX document specified, either `filename` or `file` argument must be provided"
        )

    @cached_property
    def strategy(self) -> str:
        """The requested partitioning strategy.

        This indicates whether the partitioner should undertake expensive operations like inference
        and OCR to produce a more thorough and/or accurate partitioning of the document.

        Can take several values but for PPTX purposes there is only "hi_res" and not "hi_res".
        Depending on the picture-partitioner used, images may only be OCR'ed and added to the
        element-stream when this partitioning strategy is "hi_res".
        """
        return self._strategy

    def table_metadata(self, text_as_html: str | None):
        """ElementMetadata instance suitable for use with Table element."""
        element_metadata = ElementMetadata(
            filename=self.metadata_file_path,
            # Chunking can run before the outer metadata decorator assigns the MIME type.
            filetype=FileType.PPTX.mime_type,
            last_modified=self.last_modified,
            page_number=self.page_number,
            text_as_html=text_as_html,
        )
        element_metadata.detection_origin = DETECTION_ORIGIN
        return element_metadata

    def text_metadata(self, category_depth: int = 0) -> ElementMetadata:
        """ElementMetadata instance suitable for use with Text and subtypes."""
        element_metadata = ElementMetadata(
            filename=self.metadata_file_path,
            last_modified=self.last_modified,
            page_number=self.page_number,
            category_depth=category_depth,
        )
        element_metadata.detection_origin = DETECTION_ORIGIN
        return element_metadata


# ================================================================================================
# SUB-PARTITIONERS
# ================================================================================================


class _NullPicturePartitioner:
    """Skip pictures by default, or emit their authored alt text when explicitly requested."""

    @classmethod
    def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
        """Generate an alt-text Image element without opening image data or performing OCR."""
        if not opts.include_image_alt_text:
            return
        for properties in picture._element.xpath("./p:nvPicPr/p:cNvPr"):
            parts = [properties.get(attr, "").strip() for attr in ("title", "descr")]
            # python-pptx defaults the description to the image basename.
            if re.fullmatch(
                r"[^/\\\s]+\.(?:png|jpe?g|jfif|gif|bmp|tiff?|emf|wmf|svg|webp)", parts[1], re.I
            ):
                parts[1] = ""
            text = "\n".join(dict.fromkeys(part for part in parts if part))
            if text:
                yield Image(text, metadata=opts.text_metadata(), detection_origin=DETECTION_ORIGIN)
