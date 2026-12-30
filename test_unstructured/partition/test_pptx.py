# pyright: reportPrivateUsage=false

"""Test suite for `unstructured.partition.pptx` module."""

from __future__ import annotations

import copy
import hashlib
import io
import pathlib
import tempfile
from typing import Any, Iterator, cast

import pptx
import pytest
from PIL import Image as PILImage
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.opc.constants import CONTENT_TYPE as CT
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.opc.package import Part
from pptx.opc.packuri import PackURI
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
from pptx.shapes.picture import Picture
from pptx.util import Inches
from pytest_mock import MockFixture

from test_unstructured.unit_utils import (
    FixtureRequest,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
    property_mock,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.documents.elements import (
    Element,
    ElementMetadata,
    EmailAddress,
    Image,
    ListItem,
    NarrativeText,
    PageBreak,
    Table,
    Text,
    Title,
)
from unstructured.partition.pptx import (
    PptxPartitionerOptions,
    _PptxPartitioner,
    partition_pptx,
    register_picture_partitioner,
)

EXPECTED_PPTX_OUTPUT = [
    Title(text="Adding a Bullet Slide"),
    ListItem(text="Find the bullet slide layout"),
    ListItem(text="Use _TextFrame.text for first bullet"),
    ListItem(text="Use _TextFrame.add_paragraph() for subsequent bullets"),
    NarrativeText(text="Here is a lot of text!"),
    NarrativeText(text="Here is some text in a text box!"),
]


# == document file behaviors ==============================================================


def test_partition_pptx_from_filename():
    elements = partition_pptx(example_doc_path("fake-power-point.pptx"))
    assert elements == EXPECTED_PPTX_OUTPUT
    for element in elements:
        assert element.metadata.filename == "fake-power-point.pptx"


def test_partition_pptx_from_filename_with_metadata_filename():
    elements = partition_pptx(example_doc_path("fake-power-point.pptx"), metadata_filename="test")
    assert elements == EXPECTED_PPTX_OUTPUT
    for element in elements:
        assert element.metadata.filename == "test"


def test_partition_pptx_with_spooled_file():
    """The `partition_pptx() function can handle a `SpooledTemporaryFile.

    Including one that does not have its read-pointer set to the start.
    """
    with tempfile.SpooledTemporaryFile() as spooled_temp_file:
        with open(example_doc_path("fake-power-point.pptx"), "rb") as test_file:
            spooled_temp_file.write(test_file.read())

        elements = partition_pptx(file=spooled_temp_file)

        assert elements == EXPECTED_PPTX_OUTPUT
        for element in elements:
            assert element.metadata.filename is None


def test_partition_pptx_from_file():
    with open(example_doc_path("fake-power-point.pptx"), "rb") as f:
        elements = partition_pptx(file=f)
    assert elements == EXPECTED_PPTX_OUTPUT
    assert all(e.metadata.filename is None for e in elements)


def test_partition_pptx_from_file_with_metadata_filename():
    with open(example_doc_path("fake-power-point.pptx"), "rb") as f:
        elements = partition_pptx(file=f, metadata_filename="test")
    assert elements == EXPECTED_PPTX_OUTPUT
    for element in elements:
        assert element.metadata.filename == "test"


def test_partition_pptx_raises_with_neither():
    with pytest.raises(ValueError):
        partition_pptx()


def test_partition_pptx_recurses_into_group_shapes():
    elements = partition_pptx(example_doc_path("group-shapes-nested.pptx"))
    assert [e.text for e in elements] == ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"]


def test_it_loads_a_PPTX_with_a_JPEG_misidentified_as_image_jpg(opts_args: dict[str, Any]):
    opts_args["file_path"] = example_doc_path("test-image-jpg-mime.pptx")
    opts = PptxPartitionerOptions(**opts_args)
    prs = _PptxPartitioner(opts)._presentation
    picture = cast(Picture, prs.slides[0].shapes[0])

    try:
        picture.image
    except AttributeError:
        raise AssertionError("JPEG image not recognized, needs `python-pptx>=1.0.1`")


# == page-break behaviors =================================================================


def test_partition_pptx_adds_page_breaks(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-page-breaks.pptx")

    presentation = pptx.Presentation()
    blank_slide_layout = presentation.slide_layouts[6]

    slide = presentation.slides.add_slide(blank_slide_layout)
    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is the first slide."

    slide = presentation.slides.add_slide(blank_slide_layout)
    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is the second slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert elements == [
        NarrativeText(text="This is the first slide."),
        PageBreak(text=""),
        NarrativeText(text="This is the second slide."),
    ]
    for element in elements:
        assert element.metadata.filename == "test-page-breaks.pptx"


def test_partition_pptx_page_breaks_toggle_off(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-page-breaks.pptx")

    presentation = pptx.Presentation()
    blank_slide_layout = presentation.slide_layouts[6]

    slide = presentation.slides.add_slide(blank_slide_layout)
    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is the first slide."

    slide = presentation.slides.add_slide(blank_slide_layout)
    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is the second slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename, include_page_breaks=False)

    assert elements == [
        NarrativeText(text="This is the first slide."),
        NarrativeText(text="This is the second slide."),
    ]
    for element in elements:
        assert element.metadata.filename == "test-page-breaks.pptx"


def test_partition_pptx_many_pages():
    elements = partition_pptx(example_doc_path("fake-power-point-many-pages.pptx"))

    # The page_number of PageBreak is None
    assert set(filter(None, (elt.metadata.page_number for elt in elements))) == {1, 2}
    for element in elements:
        assert element.metadata.filename == "fake-power-point-many-pages.pptx"


# == miscellaneous behaviors ==============================================================


def test_partition_pptx_orders_elements(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-ordering.pptx")
    presentation = pptx.Presentation()
    blank_slide_layout = presentation.slide_layouts[6]
    slide = presentation.slides.add_slide(blank_slide_layout)

    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is lower and should come second"

    left = top = width = height = Inches(1)
    left = top = Inches(-10)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is off the page and shouldn't appear"

    left = top = width = height = Inches(2)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = ""

    left = top = width = height = Inches(1)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "This is higher and should come first"

    top = width = height = Inches(1)
    left = Inches(0.5)
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.text = "-------------TOP-------------"

    presentation.save(filename)

    elements = partition_pptx(filename=filename)
    assert elements == [
        Text("-------------TOP-------------"),
        NarrativeText("This is higher and should come first"),
        NarrativeText("This is lower and should come second"),
    ]
    for element in elements:
        assert element.metadata.filename == "test-ordering.pptx"


def test_partition_pptx_ignores_off_slide_shapes_whose_position_has_a_zero_coordinate(
    tmp_path: pathlib.Path,
):
    """A shape at `top=0` or `left=0` is still off-slide when its other coordinate is negative."""
    filename = str(tmp_path / "test-off-slide-zero-coordinate.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(-2), Inches(0), Inches(1), Inches(1))
    txBox.text_frame.text = "This is off the left of the slide."

    txBox = slide.shapes.add_textbox(Inches(0), Inches(-2), Inches(1), Inches(1))
    txBox.text_frame.text = "This is above the slide."

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is on the slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["This is on the slide."]


def test_partition_pptx_includes_a_mostly_visible_shape_with_a_negative_origin(
    tmp_path: pathlib.Path,
):
    """A shape that mostly overlaps the slide is included even with a negative origin."""
    filename = str(tmp_path / "test-on-slide-partly-visible.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(-0.1), Inches(0), Inches(2), Inches(1))
    txBox.text_frame.text = "This box mostly overlaps the slide."

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is on the slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == [
        "This box mostly overlaps the slide.",
        "This is on the slide.",
    ]


def test_partition_pptx_excludes_shapes_that_are_mostly_outside_the_slide(
    tmp_path: pathlib.Path,
):
    """Boxes past the right or bottom edge, or mostly past the left, are excluded."""
    filename = str(tmp_path / "test-off-slide-mostly-outside.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(11), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is to the right of the slide."

    txBox = slide.shapes.add_textbox(Inches(1), Inches(8), Inches(2), Inches(1))
    txBox.text_frame.text = "This is below the slide."

    txBox = slide.shapes.add_textbox(Inches(-1.6), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "Only one fifth of this box is visible."

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is on the slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["This is on the slide."]


def test_partition_pptx_include_off_slide_shapes_keeps_a_shape_parked_off_slide(
    tmp_path: pathlib.Path,
):
    """`include_off_slide_shapes=True` skips the visibility check."""
    filename = str(tmp_path / "test-off-slide-included.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(11), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is to the right of the slide."

    presentation.save(filename)

    assert partition_pptx(filename=filename) == []

    elements = partition_pptx(filename=filename, include_off_slide_shapes=True)

    assert [e.text for e in elements] == ["This is to the right of the slide."]


def _add_group(
    parent: Any,
    children: list[Any],
    *,
    offset: tuple[int, int],
    extent: tuple[int, int],
    child_offset: tuple[int, int],
    child_extent: tuple[int, int],
    shape_id: int,
    rotation: int | None = None,
    flip_h: bool = False,
    flip_v: bool = False,
) -> Any:
    """Move the `children` XML elements into a new `p:grpSp` element appended to `parent`.

    `python-pptx` has no public API for creating a group shape, so the group is built from XML. The
    `a:off`/`a:ext` of the group place it on its parent, while `a:chOff`/`a:chExt` define the
    coordinate system its children are positioned in. `rotation` (in degrees), `flip_h`, and
    `flip_v` set the group-level `rot`/`flipH`/`flipV` attributes on `a:xfrm`.
    """
    xfrm_attributes = ""
    if rotation:
        xfrm_attributes += ' rot="%d"' % (rotation * 60000)
    if flip_h:
        xfrm_attributes += ' flipH="1"'
    if flip_v:
        xfrm_attributes += ' flipV="1"'
    group = parse_xml(
        "<p:grpSp %s>"
        "<p:nvGrpSpPr>"
        '<p:cNvPr id="%d" name="Group %d"/>'
        "<p:cNvGrpSpPr/><p:nvPr/>"
        "</p:nvGrpSpPr>"
        "<p:grpSpPr><a:xfrm%s>"
        '<a:off x="%d" y="%d"/>'
        '<a:ext cx="%d" cy="%d"/>'
        '<a:chOff x="%d" y="%d"/>'
        '<a:chExt cx="%d" cy="%d"/>'
        "</a:xfrm></p:grpSpPr>"
        "</p:grpSp>"
        % (
            nsdecls("p", "a"),
            shape_id,
            shape_id,
            xfrm_attributes,
            offset[0],
            offset[1],
            extent[0],
            extent[1],
            child_offset[0],
            child_offset[1],
            child_extent[0],
            child_extent[1],
        )
    )
    for child in children:
        parent.remove(child)
        group.append(child)
    parent.append(group)
    return group


def test_partition_pptx_maps_translated_group_child_coordinates_onto_the_slide(
    tmp_path: pathlib.Path,
):
    """A group's children are positioned in its child coordinate system, not on the slide.

    These children look far off the slide in group coordinates but the group offset puts them inside
    it, so their text must be kept.
    """
    filename = str(tmp_path / "test-group-translated-on-slide.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(10.5), Inches(10.25), Inches(1), Inches(0.5))
    txBox.text_frame.text = "Visible after the group transform."
    another_txBox = slide.shapes.add_textbox(Inches(11), Inches(10.5), Inches(0.5), Inches(0.5))
    another_txBox.text_frame.text = "Also visible after the group transform."

    _add_group(
        slide.shapes._spTree,
        [txBox._element, another_txBox._element],
        offset=(Inches(0.5), Inches(0.5)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(10), Inches(10)),
        child_extent=(Inches(2), Inches(1)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == [
        "Visible after the group transform.",
        "Also visible after the group transform.",
    ]


def test_partition_pptx_excludes_group_children_that_map_off_the_slide(
    tmp_path: pathlib.Path,
):
    """A child that looks on-slide in group coordinates but maps off-slide is excluded."""
    filename = str(tmp_path / "test-group-translated-off-slide.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(0.5), Inches(0.25), Inches(1), Inches(0.5))
    txBox.text_frame.text = "Off the slide after the group transform."

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(20), Inches(1)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(1)),
        shape_id=100,
    )

    on_slide_txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    on_slide_txBox.text_frame.text = "On the slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["On the slide."]


@pytest.mark.parametrize("flip_attribute", ["flipH", "flipV"])
@pytest.mark.parametrize(
    ("flip_value", "is_flipped"),
    [
        ("1", True),
        ("true", True),
        (" 1 ", True),
        (" true ", True),
        ("\ttrue\r\n", True),
        (None, False),
        ("0", False),
        ("false", False),
        (" false ", False),
    ],
)
def test_partition_pptx_handles_group_flip_flags(
    tmp_path: pathlib.Path,
    flip_attribute: str,
    flip_value: str | None,
    is_flipped: bool,
):
    """A group's `flipH`/`flipV` XML boolean flag mirrors children about the group center.

    Without the flip the child translates off the slide (x=11 or y=9), while with the flip it
    mirrors back onto the slide (x=8 or y=6) and is kept.
    """
    filename = str(tmp_path / "test-group-flipped.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    left, top = (3, 0) if flip_attribute == "flipH" else (0, 3)
    txBox = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(1), Inches(1))
    txBox.text_frame.text = "Visible after the group flip."

    group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(8), Inches(1)) if flip_attribute == "flipH" else (Inches(1), Inches(6)),
        extent=(Inches(4), Inches(2)) if flip_attribute == "flipH" else (Inches(2), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(2))
        if flip_attribute == "flipH"
        else (Inches(2), Inches(4)),
        shape_id=100,
    )

    if flip_value is not None:
        group.grpSpPr.xfrm.set(flip_attribute, flip_value)
    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    expected = ["Visible after the group flip."] if is_flipped else []
    assert [e.text for e in elements] == expected


def test_partition_pptx_keeps_group_child_when_the_group_is_rotated(
    tmp_path: pathlib.Path,
):
    """Rotating the group by 180 degrees brings a child at the right edge back onto the slide."""
    filename = str(tmp_path / "test-group-rotated.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(3), Inches(0), Inches(1), Inches(1))
    txBox.text_frame.text = "Visible after the 180-degree group rotation."

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(8), Inches(1)),
        extent=(Inches(4), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(2)),
        shape_id=100,
        rotation=180,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Visible after the 180-degree group rotation."]


@pytest.mark.parametrize(
    "outer_defect",
    [
        "zero_ch_ext",
        "missing_xfrm",
        "missing_off",
        "invalid_off",
        "empty_rot",
        "invalid_rot",
        "invalid_flip",
        "negative_ext",
    ],
)
def test_partition_pptx_keeps_group_child_when_an_outer_group_is_unsupported(
    tmp_path: pathlib.Path,
    outer_defect: str,
):
    """An inner transform is not left partly applied when an outer group cannot be mapped."""
    filename = str(tmp_path / "test-nested-group-unsupported-outer.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(0.5))
    txBox.text_frame.text = "Kept because the outer group transform is invalid."

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(20), Inches(0)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=101,
    )
    outer_extent = (
        (Inches(-2), Inches(2)) if outer_defect == "negative_ext" else (Inches(2), Inches(2))
    )
    outer_group = _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(0), Inches(0)),
        extent=outer_extent,
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(0), Inches(0))
        if outer_defect == "zero_ch_ext"
        else (Inches(2), Inches(2)),
        shape_id=100,
    )

    if outer_defect == "missing_xfrm":
        outer_group.grpSpPr.remove(outer_group.grpSpPr.xfrm)
    elif outer_defect == "missing_off":
        outer_group.grpSpPr.xfrm.remove(outer_group.grpSpPr.xfrm.off)
    elif outer_defect == "invalid_off":
        outer_group.grpSpPr.xfrm.off.set("x", "bad")
    elif outer_defect == "empty_rot":
        outer_group.grpSpPr.xfrm.set("rot", "   ")
    elif outer_defect == "invalid_rot":
        outer_group.grpSpPr.xfrm.set("rot", "not-an-int")
    elif outer_defect == "invalid_flip":
        outer_group.grpSpPr.xfrm.set("flipH", "yes")
    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Kept because the outer group transform is invalid."]


@pytest.mark.parametrize(
    ("rotation", "flip_h", "flip_v", "include_title"),
    [
        (20, False, False, True),
        (20, False, False, False),
        (None, True, False, True),
        (None, False, True, True),
        (20, True, False, True),
    ],
)
def test_partition_pptx_keeps_visible_text_in_rotated_or_flipped_group_with_off_slide_local_coords(
    tmp_path: pathlib.Path,
    rotation: int | None,
    flip_h: bool,
    flip_v: bool,
    include_title: bool,
):
    """Visible text in a rotated or flipped group is kept even when local coordinates are x=13in."""
    filename = str(tmp_path / "test-group-rotated-flipped-off-slide-local.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    expected: list[str] = []
    if include_title:
        title_box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(4), Inches(0.5))
        title_box.text_frame.text = "Slide Title"
        expected.append("Slide Title")

    label_one = slide.shapes.add_textbox(Inches(13), Inches(1), Inches(2), Inches(0.8))
    label_one.text_frame.text = "First grouped label."
    label_two = slide.shapes.add_textbox(Inches(13), Inches(2), Inches(2), Inches(0.8))
    label_two.text_frame.text = "Second grouped label."
    expected.extend(["First grouped label.", "Second grouped label."])

    _add_group(
        slide.shapes._spTree,
        [label_one._element, label_two._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(3), Inches(2.5)),
        child_offset=(Inches(12.5), Inches(0.5)),
        child_extent=(Inches(3), Inches(2.5)),
        shape_id=100,
        rotation=rotation,
        flip_h=flip_h,
        flip_v=flip_v,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == expected


@pytest.mark.parametrize(
    ("raw_rot", "expected_text"),
    [
        ("5400000", ["Bottom box."]),
        (" 5400000\n", ["Bottom box."]),
        ("27000000", ["Bottom box."]),
        ("-5400000", ["Top box."]),
    ],
)
def test_partition_pptx_maps_rotated_group_children_onto_and_off_the_slide(
    tmp_path: pathlib.Path,
    raw_rot: str,
    expected_text: list[str],
):
    """Group rotation keeps children swung onto the slide and excludes those swung off it."""
    filename = str(tmp_path / "test-group-rotated-bidirectional.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    top_box = slide.shapes.add_textbox(Inches(1.5), Inches(0), Inches(1), Inches(1))
    top_box.text_frame.text = "Top box."
    bottom_box = slide.shapes.add_textbox(Inches(1.5), Inches(3), Inches(1), Inches(1))
    bottom_box.text_frame.text = "Bottom box."

    group = _add_group(
        slide.shapes._spTree,
        [top_box._element, bottom_box._element],
        offset=(Inches(7.5), Inches(2.5)),
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
    )
    group.grpSpPr.xfrm.set("rot", raw_rot)

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == expected_text


@pytest.mark.parametrize(
    ("flip_h", "flip_v", "expected_text"),
    [
        (True, False, ["Top-right child."]),
        (False, True, ["Bottom-left child."]),
        (True, True, ["Bottom-right child."]),
    ],
)
def test_partition_pptx_excludes_group_children_flipped_off_the_slide(
    tmp_path: pathlib.Path,
    flip_h: bool,
    flip_v: bool,
    expected_text: list[str],
):
    """Flipping a group keeps children mirrored onto the slide and drops those mirrored off it."""
    filename = str(tmp_path / "test-group-flipped-bidirectional.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    children = []
    for x, y, text in [
        (0, 0, "Top-left child."),
        (3, 0, "Top-right child."),
        (0, 3, "Bottom-left child."),
        (3, 3, "Bottom-right child."),
    ]:
        box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(1), Inches(1))
        box.text_frame.text = text
        children.append(box._element)

    _add_group(
        slide.shapes._spTree,
        children,
        offset=(Inches(8), Inches(5.5)),
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
        flip_h=flip_h,
        flip_v=flip_v,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == expected_text


def test_partition_pptx_applies_group_flip_before_rotation(tmp_path: pathlib.Path):
    """OOXML applies `flipH`/`flipV` before `rot` (`T_rf = U^-1 * R * F * U`)."""
    filename = str(tmp_path / "test-group-flip-before-rot.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    top_left = slide.shapes.add_textbox(Inches(0), Inches(0), Inches(1), Inches(1))
    top_left.text_frame.text = "Moved off-slide when flip precedes rotation."
    bottom_left = slide.shapes.add_textbox(Inches(0), Inches(3), Inches(1), Inches(1))
    bottom_left.text_frame.text = "Kept on-slide when flip precedes rotation."

    _add_group(
        slide.shapes._spTree,
        [top_left._element, bottom_left._element],
        offset=(Inches(7.5), Inches(2.5)),
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
        rotation=90,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Kept on-slide when flip precedes rotation."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Moved off-slide when flip precedes rotation.",
        "Kept on-slide when flip precedes rotation.",
    ]


def test_partition_pptx_negates_leaf_rotation_under_flipped_group(tmp_path: pathlib.Path):
    """A horizontally flipped group mirrors a rotated leaf before applying the group's rotation."""
    filename = str(tmp_path / "test-group-flipped-rotated-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    kept_leaf = slide.shapes.add_textbox(Inches(1), Inches(2.5), Inches(4), Inches(1))
    kept_leaf.text_frame.text = "Mirrored to upright 90 degrees."
    kept_leaf.rotation = 315

    dropped_leaf = slide.shapes.add_textbox(Inches(1), Inches(2.5), Inches(4), Inches(1))
    dropped_leaf.text_frame.text = "Mirrored to horizontal 0 degrees."
    dropped_leaf.rotation = 45

    _add_group(
        slide.shapes._spTree,
        [kept_leaf._element, dropped_leaf._element],
        offset=(Inches(6.2), Inches(4.4)),
        extent=(Inches(6), Inches(6)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(6), Inches(6)),
        shape_id=100,
        rotation=45,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Mirrored to upright 90 degrees."
    ]


def test_partition_pptx_maps_nested_rotated_and_flipped_groups(tmp_path: pathlib.Path):
    """Nested rotated and flipped groups compose from innermost to outermost."""
    filename = str(tmp_path / "test-nested-rotated-flipped-groups.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(13.5), Inches(12), Inches(1), Inches(1))
    visible_box.text_frame.text = "Visible through nested rotation and flip."
    off_slide_box = slide.shapes.add_textbox(Inches(13.5), Inches(15), Inches(1), Inches(1))
    off_slide_box.text_frame.text = "Off-slide through nested rotation and flip."

    inner_group = _add_group(
        slide.shapes._spTree,
        [visible_box._element, off_slide_box._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(12), Inches(12)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=101,
        rotation=90,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(8), Inches(1)),
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible through nested rotation and flip."
    ]


def test_partition_pptx_maps_rotated_nonuniformly_scaled_group_with_unrotated_leaf(
    tmp_path: pathlib.Path,
):
    """A nonuniformly scaled group that is itself rotated/flipped maps unrotated leaves cleanly."""
    filename = str(tmp_path / "test-group-nonuniform-rotated-unrotated-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(13), Inches(10.5), Inches(1), Inches(1))
    visible_box.text_frame.text = "Visible in rotated nonuniform group."
    off_slide_box = slide.shapes.add_textbox(Inches(20), Inches(10.5), Inches(1), Inches(1))
    off_slide_box.text_frame.text = "Off-slide in rotated nonuniform group."

    _add_group(
        slide.shapes._spTree,
        [visible_box._element, off_slide_box._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(6), Inches(2)),
        child_offset=(Inches(12), Inches(10)),
        child_extent=(Inches(3), Inches(2)),
        shape_id=100,
        rotation=20,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible in rotated nonuniform group."
    ]


def test_partition_pptx_falls_back_when_nonuniform_outer_group_wraps_rotated_inner_group(
    tmp_path: pathlib.Path,
):
    """Nonuniform outer scaling wrapping a rotated inner group falls back to the leaf's own box."""
    filename = str(tmp_path / "test-nested-nonuniform-outer-rotated-inner.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(4))
    txBox.text_frame.text = "Kept under nonuniform outer scaling wrapping rotated inner group."

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(1), Inches(4)),
        child_offset=(Inches(1), Inches(1)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=101,
        rotation=30,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(1), Inches(1.75)),
        extent=(Inches(8), Inches(4)),
        child_offset=(Inches(1), Inches(1)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Kept under nonuniform outer scaling wrapping rotated inner group."
    ]


@pytest.mark.parametrize("shape_kind", ["zero_area", "sizeless"])
def test_partition_pptx_maps_point_origin_in_rotated_and_flipped_group(
    tmp_path: pathlib.Path,
    shape_kind: str,
):
    """Zero-area and sizeless children map their origin through a rotated or flipped group."""
    filename = str(tmp_path / f"test-group-{shape_kind}-rotated-flipped.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    size = Inches(0) if shape_kind == "zero_area" else Inches(1)
    on_slide = slide.shapes.add_textbox(Inches(13), Inches(1), size, size)
    on_slide.text_frame.text = "Point child on slide."
    off_slide = slide.shapes.add_textbox(Inches(25), Inches(1), size, size)
    off_slide.text_frame.text = "Point child off slide."
    if shape_kind == "sizeless":
        on_slide._element.spPr.xfrm.remove(on_slide._element.spPr.xfrm.ext)
        off_slide._element.spPr.xfrm.remove(off_slide._element.spPr.xfrm.ext)

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(3), Inches(2.5)),
        child_offset=(Inches(12.5), Inches(0.5)),
        child_extent=(Inches(3), Inches(2.5)),
        shape_id=100,
        rotation=20,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == ["Point child on slide."]


@pytest.mark.parametrize(
    ("shape_size", "group_offset", "off_slide_origin"),
    [
        ((Inches(4), Inches(0)), (Inches(7), Inches(4)), (Inches(4), Inches(0))),
        ((Inches(0), Inches(4)), (Inches(-1), Inches(4)), (Inches(0), Inches(4))),
    ],
    ids=["zero_height", "zero_width"],
)
def test_partition_pptx_uses_origin_rule_for_single_zero_dimension_leaf_in_rotated_group(
    tmp_path: pathlib.Path,
    shape_size: tuple[int, int],
    group_offset: tuple[int, int],
    off_slide_origin: tuple[int, int],
):
    """Zero-height and zero-width leaves keep the origin visibility check under oblique rotation.

    Corner mapping through a 45-degree group rotation gives a 4x0 or 0x4 shape positive
    axis-aligned bounds with ~35% slide overlap, which would fail the 50% area check even though
    the mapped origin lies on the slide.
    """
    width, height = shape_size
    off_left, off_top = off_slide_origin
    filename = str(tmp_path / "test-group-single-zero-dim-rotated.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    on_slide = slide.shapes.add_textbox(Inches(0), Inches(0), width, height)
    on_slide.text_frame.text = "Zero-area leaf with on-slide origin."
    off_slide = slide.shapes.add_textbox(off_left, off_top, width, height)
    off_slide.text_frame.text = "Zero-area leaf with off-slide origin."

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=group_offset,
        extent=(Inches(4), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
        rotation=45,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Zero-area leaf with on-slide origin."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Zero-area leaf with on-slide origin.",
        "Zero-area leaf with off-slide origin.",
    ]


@pytest.mark.parametrize(
    (
        "shape_size",
        "group_offset",
        "group_extent",
        "on_slide_pos",
        "off_slide_pos",
        "rotation",
        "flip_h",
        "flip_v",
    ),
    [
        (
            (Inches(4), Inches(0)),
            (Inches(7), Inches(1)),
            (Inches(8), Inches(2)),
            (Inches(1.5), Inches(1)),
            (Inches(0.5), Inches(1)),
            None,
            True,
            False,
        ),
        (
            (Inches(0), Inches(4)),
            (Inches(1), Inches(4.5)),
            (Inches(2), Inches(8)),
            (Inches(1), Inches(1.5)),
            (Inches(1), Inches(0.5)),
            None,
            False,
            True,
        ),
        (
            (Inches(0), Inches(4)),
            (Inches(7), Inches(0)),
            (Inches(8), Inches(8)),
            (Inches(4), Inches(1.5)),
            (Inches(4), Inches(0.5)),
            90,
            False,
            False,
        ),
        (
            (Inches(4), Inches(0)),
            (Inches(7), Inches(1)),
            (Inches(8), Inches(2)),
            (Inches(1.5), Inches(1)),
            (Inches(0.5), Inches(1)),
            180,
            False,
            False,
        ),
        (
            (Inches(0), Inches(4)),
            (Inches(1), Inches(4.5)),
            (Inches(2), Inches(8)),
            (Inches(1), Inches(1.5)),
            (Inches(1), Inches(0.5)),
            180,
            False,
            False,
        ),
        (
            (Inches(4), Inches(0)),
            (Inches(1), Inches(4.5)),
            (Inches(8), Inches(8)),
            (Inches(1.5), Inches(4)),
            (Inches(0.5), Inches(4)),
            270,
            False,
            False,
        ),
    ],
    ids=[
        "flip_h_zero_height",
        "flip_v_zero_width",
        "rot_90_zero_width",
        "rot_180_zero_height",
        "rot_180_zero_width",
        "rot_270_zero_height",
    ],
)
def test_partition_pptx_maps_single_zero_dimension_leaf_top_left_in_axis_aligned_group(
    tmp_path: pathlib.Path,
    shape_size: tuple[int, int],
    group_offset: tuple[int, int],
    group_extent: tuple[int, int],
    on_slide_pos: tuple[int, int],
    off_slide_pos: tuple[int, int],
    rotation: int | None,
    flip_h: bool,
    flip_v: bool,
):
    """Axis-aligned flipped/quarter-turn groups test zero-area segments at their rendered top-left.

    Mapping only the local `(left, top)` would test the far end of the rendered segment (off-slide
    for `on_slide`), while raw coordinates are on-slide for `off_slide`.
    """
    width, height = shape_size
    on_left, on_top = on_slide_pos
    off_left, off_top = off_slide_pos
    filename = str(tmp_path / "test-group-single-zero-dim-axis-aligned.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    on_slide = slide.shapes.add_textbox(on_left, on_top, width, height)
    on_slide.text_frame.text = "Segment with rendered top-left on slide."
    off_slide = slide.shapes.add_textbox(off_left, off_top, width, height)
    off_slide.text_frame.text = "Segment with rendered top-left off slide."

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=group_offset,
        extent=group_extent,
        child_offset=(Inches(0), Inches(0)),
        child_extent=group_extent,
        shape_id=100,
        rotation=rotation,
        flip_h=flip_h,
        flip_v=flip_v,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Segment with rendered top-left on slide."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Segment with rendered top-left off slide.",
        "Segment with rendered top-left on slide.",
    ]


@pytest.mark.parametrize(
    ("shape_size", "leaf_rotation", "on_slide_pos", "off_slide_pos"),
    [
        ((Inches(4), Inches(0)), 90, (Inches(-1), Inches(3)), (Inches(8.5), Inches(3))),
        ((Inches(4), Inches(0)), 270, (Inches(-1), Inches(6)), (Inches(8.5), Inches(6))),
        ((Inches(0), Inches(4)), 90, (Inches(8.5), Inches(-1)), (Inches(3), Inches(6.5))),
        ((Inches(0), Inches(4)), 270, (Inches(3), Inches(-1)), (Inches(3), Inches(6.5))),
    ],
    ids=[
        "zero_height_rot_90",
        "zero_height_rot_270",
        "zero_width_rot_90",
        "zero_width_rot_270",
    ],
)
def test_partition_pptx_maps_rotated_single_zero_dimension_leaf_in_group(
    tmp_path: pathlib.Path,
    shape_size: tuple[int, int],
    leaf_rotation: int,
    on_slide_pos: tuple[int, int],
    off_slide_pos: tuple[int, int],
):
    """Quarter-turn leaf rotation on a zero-width/zero-height grouped shape maps its rendered ends.

    For `on_slide`, the unrotated origin is off-slide (and for 270 deg zero-height / 90 deg
    zero-width, the rotated first endpoint is also off-slide), while the rendered top-left is on
    the slide. For `off_slide`, the unrotated origin is on-slide while the rendered line is off it.
    """
    width, height = shape_size
    on_left, on_top = on_slide_pos
    off_left, off_top = off_slide_pos
    filename = str(tmp_path / "test-group-rotated-single-zero-dim-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    on_slide = slide.shapes.add_textbox(on_left, on_top, width, height)
    on_slide.text_frame.text = "Rotated zero-area leaf on slide."
    on_slide.rotation = leaf_rotation
    off_slide = slide.shapes.add_textbox(off_left, off_top, width, height)
    off_slide.text_frame.text = "Rotated zero-area leaf off slide."
    off_slide.rotation = leaf_rotation

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(10), Inches(7.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(10), Inches(7.5)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Rotated zero-area leaf on slide."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Rotated zero-area leaf on slide.",
        "Rotated zero-area leaf off slide.",
    ]


def test_partition_pptx_uses_rotated_origin_for_oblique_single_zero_dimension_leaf_in_group(
    tmp_path: pathlib.Path,
):
    """An obliquely rotated zero-area leaf is kept when either rotated end lies on the slide."""
    filename = str(tmp_path / "test-group-oblique-single-zero-dim-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    # Runs from (1.59, -0.41) to (4.41, 2.41): first endpoint is off-slide while second is on-slide.
    on_slide_second_end = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(0))
    on_slide_second_end.text_frame.text = "Oblique 45-degree leaf with second end on slide."
    on_slide_second_end.rotation = 45

    # Same rendered line with endpoints swapped (first endpoint on-slide, second off-slide).
    on_slide_225 = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(0))
    on_slide_225.text_frame.text = "Oblique 225-degree leaf with first end on slide."
    on_slide_225.rotation = 225

    on_slide = slide.shapes.add_textbox(Inches(-0.5), Inches(3), Inches(4), Inches(0))
    on_slide.text_frame.text = "Oblique zero-area leaf with rotated origin on slide."
    on_slide.rotation = 45

    off_slide = slide.shapes.add_textbox(Inches(9.5), Inches(3), Inches(4), Inches(0))
    off_slide.text_frame.text = "Oblique zero-area leaf with both ends off slide."
    off_slide.rotation = 45

    # Both rotated endpoints (11.91, 5.09) and (9.09, 7.91) lie outside the 10x7.5 slide, whereas
    # their bounding-box minimum corner (9.09, 5.09) would falsely land on the slide.
    off_slide_135 = slide.shapes.add_textbox(Inches(8.5), Inches(6.5), Inches(4), Inches(0))
    off_slide_135.text_frame.text = "Oblique 135-degree zero-area leaf off slide."
    off_slide_135.rotation = 135

    _add_group(
        slide.shapes._spTree,
        [
            on_slide_second_end._element,
            on_slide_225._element,
            on_slide._element,
            off_slide._element,
            off_slide_135._element,
        ],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(10), Inches(7.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(10), Inches(7.5)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Oblique 45-degree leaf with second end on slide.",
        "Oblique 225-degree leaf with first end on slide.",
        "Oblique zero-area leaf with rotated origin on slide.",
    ]


def test_partition_pptx_keeps_diagonal_zero_area_leaf_crossing_slide_with_both_ends_off_slide(
    tmp_path: pathlib.Path,
):
    """A diagonal zero-area segment with both ends off-slide is kept if >=50% of its bbox overlaps.

    For `(-0.6, 0.4)` `6x0` rotated `345°`, the endpoints `(-0.50, 1.18)` and `(5.30, -0.38)` are
    both off the 10x7.5 slide, while ~69% of its bounding box (~67% of the line) lies on the slide.
    """
    filename = str(tmp_path / "test-group-diagonal-crossing-zero-dim-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    crossing_zero_width = slide.shapes.add_textbox(Inches(0.4), Inches(-0.6), Inches(0), Inches(6))
    crossing_zero_width.text_frame.text = "Crossing 0x6 diagonal with both ends off slide."
    crossing_zero_width.rotation = 15

    crossing_zero_height = slide.shapes.add_textbox(Inches(-0.6), Inches(0.4), Inches(6), Inches(0))
    crossing_zero_height.text_frame.text = "Crossing 6x0 diagonal with both ends off slide."
    crossing_zero_height.rotation = 345

    # Both endpoints (11.91, 5.09) and (9.09, 7.91) are off-slide and only ~27.6% of its bbox
    # overlaps the slide, so it stays excluded.
    mostly_outside_crossing = slide.shapes.add_textbox(
        Inches(8.5), Inches(6.5), Inches(4), Inches(0)
    )
    mostly_outside_crossing.text_frame.text = "Diagonal crossing mostly outside slide."
    mostly_outside_crossing.rotation = 135

    _add_group(
        slide.shapes._spTree,
        [
            crossing_zero_width._element,
            crossing_zero_height._element,
            mostly_outside_crossing._element,
        ],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(10), Inches(7.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(10), Inches(7.5)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Crossing 0x6 diagonal with both ends off slide.",
        "Crossing 6x0 diagonal with both ends off slide.",
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Crossing 0x6 diagonal with both ends off slide.",
        "Crossing 6x0 diagonal with both ends off slide.",
        "Diagonal crossing mostly outside slide.",
    ]


def test_partition_pptx_maps_single_zero_dim_leaf_when_leaf_and_group_rotations_sum_to_half_turn(
    tmp_path: pathlib.Path,
):
    """A 45-degree leaf inside a 135-degree group renders horizontally and uses its left end."""
    filename = str(tmp_path / "test-group-135-leaf-45-zero-dim.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    # Maps to a horizontal line x=6.36..10.36 at y=2.87: right end (first) is off-slide, left is on.
    on_slide = slide.shapes.add_textbox(Inches(0), Inches(2), Inches(4), Inches(0))
    on_slide.text_frame.text = "Combined 180-degree horizontal line on slide."
    on_slide.rotation = 45

    # Raw (0, 7) is on-slide, but maps to a horizontal line x=2.82..6.82 at y=-0.67 (off-slide).
    off_slide = slide.shapes.add_textbox(Inches(0), Inches(7), Inches(4), Inches(0))
    off_slide.text_frame.text = "Combined 180-degree horizontal line off slide."
    off_slide.rotation = 45

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(10), Inches(7.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(10), Inches(7.5)),
        shape_id=100,
        rotation=135,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Combined 180-degree horizontal line on slide."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Combined 180-degree horizontal line on slide.",
        "Combined 180-degree horizontal line off slide.",
    ]


@pytest.mark.parametrize(
    (
        "group_offset",
        "group_extent",
        "group_rotation",
        "flip_h",
        "flip_v",
        "leaf_rotation",
        "on_slide_pos",
        "off_slide_pos",
    ),
    [
        (
            (Inches(7), Inches(1)),
            (Inches(8), Inches(2)),
            179,
            False,
            False,
            0,
            (Inches(1.5), Inches(1)),
            (Inches(0.5), Inches(1)),
        ),
        (
            (Inches(0), Inches(3)),
            (Inches(10), Inches(8)),
            None,
            False,
            True,
            90,
            (Inches(-1), Inches(2)),
            (Inches(1), Inches(0.5)),
        ),
        (
            (Inches(6), Inches(1)),
            (Inches(8), Inches(4)),
            None,
            True,
            False,
            45,
            (Inches(2), Inches(1)),
            (Inches(0), Inches(1)),
        ),
    ],
    ids=[
        "group_rot_179",
        "leaf_rot_90_in_flip_v_group",
        "leaf_rot_45_in_flip_h_group",
    ],
)
def test_partition_pptx_maps_single_zero_dim_leaf_with_combined_group_rotation_or_flip(
    tmp_path: pathlib.Path,
    group_offset: tuple[int, int],
    group_extent: tuple[int, int],
    group_rotation: int | None,
    flip_h: bool,
    flip_v: bool,
    leaf_rotation: int,
    on_slide_pos: tuple[int, int],
    off_slide_pos: tuple[int, int],
):
    """Single-zero-dimension leaves compose leaf rotation with near-half-turn and flipped groups."""
    on_left, on_top = on_slide_pos
    off_left, off_top = off_slide_pos
    filename = str(tmp_path / "test-group-zero-dim-combined-transforms.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    on_slide = slide.shapes.add_textbox(on_left, on_top, Inches(4), Inches(0))
    on_slide.text_frame.text = "Visible under combined leaf and group transform."
    on_slide.rotation = leaf_rotation

    off_slide = slide.shapes.add_textbox(off_left, off_top, Inches(4), Inches(0))
    off_slide.text_frame.text = "Off-slide under combined leaf and group transform."
    off_slide.rotation = leaf_rotation

    _add_group(
        slide.shapes._spTree,
        [on_slide._element, off_slide._element],
        offset=group_offset,
        extent=group_extent,
        child_offset=(Inches(0), Inches(0)),
        child_extent=group_extent,
        shape_id=100,
        rotation=group_rotation,
        flip_h=flip_h,
        flip_v=flip_v,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible under combined leaf and group transform."
    ]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Off-slide under combined leaf and group transform.",
        "Visible under combined leaf and group transform.",
    ]


def test_partition_pptx_keeps_rotated_single_zero_dimension_leaf_under_nonuniform_group_scaling(
    tmp_path: pathlib.Path,
):
    """Nonuniform group scaling wrapping a rotated single-zero-dimension leaf falls back safely."""
    filename = str(tmp_path / "test-group-nonuniform-rotated-zero-dim-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(0))
    txBox.text_frame.text = "Kept via fallback under nonuniform scaling."
    txBox.rotation = 90

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(20), Inches(1)),
        extent=(Inches(8), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Kept via fallback under nonuniform scaling."
    ]


@pytest.mark.parametrize("rotated_target", ["rotated_leaf", "rotated_inner_group"])
def test_partition_pptx_maps_rotated_shape_under_emu_rounded_proportional_group_scaling(
    tmp_path: pathlib.Path,
    rotated_target: str,
):
    """Proportionally resized groups with 1-EMU rounding discrepancies are treated as uniform."""
    filename = str(tmp_path / f"test-group-emu-rounded-{rotated_target}.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(14), Inches(1), Inches(4), Inches(2))
    visible_box.text_frame.text = "Visible under EMU-rounded proportional scaling."
    off_slide_box = slide.shapes.add_textbox(Inches(2), Inches(1), Inches(2), Inches(1))
    off_slide_box.text_frame.text = "Off-slide under EMU-rounded proportional scaling."

    if rotated_target == "rotated_leaf":
        visible_box.rotation = 30
        off_slide_box.rotation = 30
        children = [visible_box._element, off_slide_box._element]
        outer_rotation: int | None = 20
    else:
        inner_group = _add_group(
            slide.shapes._spTree,
            [visible_box._element, off_slide_box._element],
            offset=(Inches(12), Inches(0)),
            extent=(Inches(10), Inches(7.5)),
            child_offset=(Inches(12), Inches(0)),
            child_extent=(Inches(10), Inches(7.5)),
            shape_id=101,
            rotation=20,
        )
        children = [inner_group]
        outer_rotation = None

    _add_group(
        slide.shapes._spTree,
        children,
        offset=(Inches(2), Inches(2)),
        extent=(4572000, 3429000),
        child_offset=(Inches(12), Inches(0)),
        child_extent=(9144000, 6858001),
        shape_id=100,
        rotation=outer_rotation,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible under EMU-rounded proportional scaling."
    ]


@pytest.mark.parametrize(
    ("middle_rotation", "middle_flip_h", "middle_flip_v"),
    [
        (180, False, False),
        (None, True, False),
        (None, False, True),
    ],
    ids=["rot_180", "flip_h", "flip_v"],
)
def test_partition_pptx_maps_rotated_leaf_when_half_turn_or_flip_separates_reciprocal_scales(
    tmp_path: pathlib.Path,
    middle_rotation: int | None,
    middle_flip_h: bool,
    middle_flip_v: bool,
):
    """A 180-degree or flipped middle group commutes with scaling so reciprocal scales cancel."""
    filename = str(tmp_path / "test-reciprocal-scales-half-turn-or-flip.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(13), Inches(1), Inches(2), Inches(1))
    visible_box.text_frame.text = "Visible rotated leaf across half-turn or flip."
    visible_box.rotation = 30
    off_slide_box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    off_slide_box.text_frame.text = "Off-slide rotated leaf across half-turn or flip."
    off_slide_box.rotation = 30

    inner_group = _add_group(
        slide.shapes._spTree,
        [visible_box._element, off_slide_box._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(6), Inches(4)),
        child_offset=(Inches(12), Inches(0)),
        child_extent=(Inches(3), Inches(4)),
        shape_id=102,
    )
    middle_group = _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(6), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(6), Inches(4)),
        shape_id=101,
        rotation=middle_rotation,
        flip_h=middle_flip_h,
        flip_v=middle_flip_v,
    )
    _add_group(
        slide.shapes._spTree,
        [middle_group],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(3), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(6), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible rotated leaf across half-turn or flip."
    ]


def test_partition_pptx_maps_180_degree_rotated_leaf_under_nonuniform_group_scaling(
    tmp_path: pathlib.Path,
):
    """A 180-degree leaf rotation commutes with nonuniform group scaling and maps accurately."""
    filename = str(tmp_path / "test-180-rotated-leaf-nonuniform-scale.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(13), Inches(10.5), Inches(1), Inches(1))
    visible_box.text_frame.text = "Visible 180-degree leaf under nonuniform scale."
    visible_box.rotation = 180
    off_slide_box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(1))
    off_slide_box.text_frame.text = "Off-slide 180-degree leaf under nonuniform scale."
    off_slide_box.rotation = 180

    _add_group(
        slide.shapes._spTree,
        [visible_box._element, off_slide_box._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(6), Inches(2)),
        child_offset=(Inches(12), Inches(10)),
        child_extent=(Inches(3), Inches(2)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible 180-degree leaf under nonuniform scale."
    ]


def test_partition_pptx_maps_children_in_zero_extent_rotated_group(tmp_path: pathlib.Path):
    """A rotated group with zero `a:ext` collapses children onto its origin for visibility."""
    filename = str(tmp_path / "test-zero-extent-rotated-group.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    on_slide_box = slide.shapes.add_textbox(Inches(13), Inches(13), Inches(2), Inches(1))
    on_slide_box.text_frame.text = "Collapsed onto slide."
    off_slide_box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    off_slide_box.text_frame.text = "Collapsed off slide."

    _add_group(
        slide.shapes._spTree,
        [on_slide_box._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(0), Inches(0)),
        child_offset=(Inches(12), Inches(12)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=100,
        rotation=45,
        flip_h=True,
    )
    _add_group(
        slide.shapes._spTree,
        [off_slide_box._element],
        offset=(Inches(20), Inches(2)),
        extent=(Inches(0), Inches(0)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(4)),
        shape_id=101,
        rotation=45,
        flip_h=True,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == ["Collapsed onto slide."]
    assert [e.text for e in partition_pptx(filename=filename, include_off_slide_shapes=True)] == [
        "Collapsed off slide.",
        "Collapsed onto slide.",
    ]


def test_partition_pptx_maps_grouped_title_placeholder_in_rotated_group(tmp_path: pathlib.Path):
    """A title placeholder moved into a rotated group respects mapped on-slide visibility.

    `slide.shapes.title` only checks top-level shapes, so a grouped title placeholder runs through
    the ordinary shape path (including when it carries no local `a:xfrm`).
    """
    filename = str(tmp_path / "test-title-shape-in-rotated-group.pptx")
    presentation = pptx.Presentation()

    on_slide = presentation.slides.add_slide(presentation.slide_layouts[0])
    on_title = on_slide.shapes.title
    assert on_title is not None
    on_title.text = "Visible Grouped Title"
    on_title.left, on_title.top, on_title.width, on_title.height = (
        Inches(13),
        Inches(1),
        Inches(2),
        Inches(1),
    )
    _add_group(
        on_slide.shapes._spTree,
        [on_title._element],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(3), Inches(2.5)),
        child_offset=(Inches(12.5), Inches(0.5)),
        child_extent=(Inches(3), Inches(2.5)),
        shape_id=100,
        rotation=20,
    )

    off_slide = presentation.slides.add_slide(presentation.slide_layouts[0])
    off_title = off_slide.shapes.title
    assert off_title is not None
    off_title.text = "Off-Slide Grouped Title"
    off_title.left, off_title.top, off_title.width, off_title.height = (
        Inches(1),
        Inches(1),
        Inches(2),
        Inches(1),
    )
    _add_group(
        off_slide.shapes._spTree,
        [off_title._element],
        offset=(Inches(20), Inches(2)),
        extent=(Inches(3), Inches(2.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(3), Inches(2.5)),
        shape_id=101,
        rotation=20,
    )

    no_xfrm_slide = presentation.slides.add_slide(presentation.slide_layouts[0])
    no_xfrm_title = no_xfrm_slide.shapes.title
    assert no_xfrm_title is not None
    no_xfrm_title.text = "Inherited Position Grouped Title"
    _add_group(
        no_xfrm_slide.shapes._spTree,
        [no_xfrm_title._element],
        offset=(Inches(20), Inches(2)),
        extent=(Inches(3), Inches(2.5)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(3), Inches(2.5)),
        shape_id=102,
        rotation=20,
    )

    presentation.save(filename)
    elements = partition_pptx(filename=filename, include_page_breaks=False)
    assert all(isinstance(e, Title) for e in elements)
    assert [e.text for e in elements] == [
        "Visible Grouped Title",
        "Inherited Position Grouped Title",
    ]
    all_elements = partition_pptx(
        filename=filename, include_page_breaks=False, include_off_slide_shapes=True
    )
    assert all(isinstance(e, Title) for e in all_elements)
    assert [e.text for e in all_elements] == [
        "Visible Grouped Title",
        "Off-Slide Grouped Title",
        "Inherited Position Grouped Title",
    ]


@pytest.mark.parametrize("outer_rotation", [0, 45])
def test_partition_pptx_maps_rotated_leaf_under_reciprocal_ancestor_scales(
    tmp_path: pathlib.Path,
    outer_rotation: int,
):
    """Reciprocal ancestor scales with a uniform combined scale map rotated leaves accurately."""
    filename = str(tmp_path / f"test-reciprocal-scales-outer-rot-{outer_rotation}.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    visible_box = slide.shapes.add_textbox(Inches(13), Inches(1), Inches(2), Inches(1))
    visible_box.text_frame.text = "Visible rotated leaf under reciprocal scales."
    visible_box.rotation = 30
    off_slide_box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    off_slide_box.text_frame.text = "Off-slide rotated leaf under reciprocal scales."
    off_slide_box.rotation = 30

    inner_group = _add_group(
        slide.shapes._spTree,
        [visible_box._element, off_slide_box._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(6), Inches(4)),
        child_offset=(Inches(12), Inches(0)),
        child_extent=(Inches(3), Inches(4)),
        shape_id=101,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(2), Inches(2)),
        extent=(Inches(3), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(6), Inches(4)),
        shape_id=100,
        rotation=outer_rotation,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Visible rotated leaf under reciprocal scales."
    ]


def test_partition_pptx_falls_back_when_rotation_separates_reciprocal_scales(
    tmp_path: pathlib.Path,
):
    """A group rotation between reciprocal scales prevents them from cancelling out."""
    filename = str(tmp_path / "test-rotated-between-reciprocal-scales.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(4))
    txBox.text_frame.text = "Kept via fallback when rotation separates reciprocal scales."
    txBox.rotation = 30

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(2), Inches(4)),
        child_offset=(Inches(1), Inches(1)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=101,
        rotation=20,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(20), Inches(1)),
        extent=(Inches(1), Inches(4)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)
    assert [e.text for e in partition_pptx(filename=filename)] == [
        "Kept via fallback when rotation separates reciprocal scales."
    ]


def test_partition_pptx_include_off_slide_shapes_keeps_an_off_slide_group_child(
    tmp_path: pathlib.Path,
):
    """`include_off_slide_shapes=True` skips the visibility check for group children as well."""
    filename = str(tmp_path / "test-group-translated-off-slide-included.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(0.5), Inches(0.25), Inches(1), Inches(0.5))
    txBox.text_frame.text = "Kept by include_off_slide_shapes."

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(20), Inches(1)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(1)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename, include_off_slide_shapes=True)

    assert [e.text for e in elements] == ["Kept by include_off_slide_shapes."]


def test_partition_pptx_maps_scaled_group_child_coordinates_onto_the_slide(
    tmp_path: pathlib.Path,
):
    """A group's `a:ext` and `a:chExt` scale child positions and sizes, not just translate them."""
    filename = str(tmp_path / "test-group-scaled.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    # -- scaled down: raw coordinates are off-slide but map onto it --
    txBox = slide.shapes.add_textbox(Inches(20), Inches(20), Inches(4), Inches(4))
    txBox.text_frame.text = "Visible after the group scale."
    # -- scaled up: raw coordinates are on-slide but map off it --
    off_slide_txBox = slide.shapes.add_textbox(Inches(2.5), Inches(2.5), Inches(0.5), Inches(0.5))
    off_slide_txBox.text_frame.text = "Off the slide after the group scale."

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(0.5), Inches(0.5)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(8), Inches(8)),
        shape_id=100,
    )
    _add_group(
        slide.shapes._spTree,
        [off_slide_txBox._element],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(8), Inches(8)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=101,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Visible after the group scale."]


def test_partition_pptx_uses_the_rotated_bounds_of_a_grouped_leaf(
    tmp_path: pathlib.Path,
):
    """A grouped leaf rotates about its center, so the mapped box is the rotated bounds.

    The translated unrotated box hangs off the bottom of the slide by more than half its area, but
    the leaf is turned upright, and the rotated bounds are visible.
    """
    filename = str(tmp_path / "test-group-rotated-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(3), Inches(0), Inches(4), Inches(1))
    txBox.text_frame.text = "Visible as a rotated box."
    txBox.rotation = 90

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(4), Inches(6.9)),
        extent=(Inches(4), Inches(1)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(4), Inches(1)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Visible as a rotated box."]


def test_partition_pptx_keeps_a_rotated_leaf_under_nonuniform_group_scaling(
    tmp_path: pathlib.Path,
):
    """Unequal group scaling and leaf rotation do not commute, so the leaf keeps its own box.

    Scaling the rotated box instead of rotating the scaled box widens it to about 22.9 inches,
    leaving 43.6% of it visible, while the leaf's own box is fully on the slide.
    """
    filename = str(tmp_path / "test-group-nonuniform-rotated-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(4))
    txBox.text_frame.text = "Kept under nonuniform group scaling."
    txBox.rotation = 30

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(1), Inches(1.75)),
        extent=(Inches(8), Inches(4)),
        child_offset=(Inches(1), Inches(1)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Kept under nonuniform group scaling."]


def test_partition_pptx_keeps_a_rotated_leaf_under_nested_nonuniform_group_scaling(
    tmp_path: pathlib.Path,
):
    """The accumulated scale is nonuniform although the inner group's own scale is uniform."""
    filename = str(tmp_path / "test-nested-group-nonuniform-rotated-leaf.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(4))
    txBox.text_frame.text = "Kept under nested nonuniform group scaling."
    txBox.rotation = 30

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(2), Inches(8)),
        child_offset=(Inches(1), Inches(1)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=101,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(4), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(1), Inches(4)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Kept under nested nonuniform group scaling."]


def test_partition_pptx_group_with_zero_area_child_coordinates_keeps_previous_behavior(
    tmp_path: pathlib.Path,
):
    """A group whose `chExt` has no area cannot be mapped, so coordinates are used as before."""
    filename = str(tmp_path / "test-group-zero-child-extent.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "Kept by the previous on-slide check."

    _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(20), Inches(20)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(0), Inches(0)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Kept by the previous on-slide check."]


def test_partition_pptx_maps_nested_group_child_coordinates_onto_the_slide(
    tmp_path: pathlib.Path,
):
    """Each ancestor group's transform is applied, from the innermost group outwards."""
    filename = str(tmp_path / "test-nested-group-on-slide.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(12.5), Inches(12.5), Inches(0.5), Inches(0.5))
    txBox.text_frame.text = "Visible through two group transforms."

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(0.5), Inches(0.5)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(12), Inches(12)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=101,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(0.5), Inches(0.5)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=100,
    )

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["Visible through two group transforms."]


def test_partition_pptx_excludes_nested_group_children_that_map_off_the_slide(
    tmp_path: pathlib.Path,
):
    """A nested child that looks on-slide in group coordinates but maps off-slide is excluded."""
    filename = str(tmp_path / "test-nested-group-off-slide.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(0.25), Inches(0.25), Inches(1), Inches(0.5))
    txBox.text_frame.text = "Off the slide after two group transforms."

    inner_group = _add_group(
        slide.shapes._spTree,
        [txBox._element],
        offset=(Inches(0), Inches(0)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=101,
    )
    _add_group(
        slide.shapes._spTree,
        [inner_group],
        offset=(Inches(20), Inches(0)),
        extent=(Inches(2), Inches(2)),
        child_offset=(Inches(0), Inches(0)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=100,
    )

    presentation.save(filename)

    assert partition_pptx(filename=filename) == []


def test_partition_pptx_top_level_shape_visibility_is_unchanged(tmp_path: pathlib.Path):
    """Shapes that are not inside a group keep the original on-slide check."""
    filename = str(tmp_path / "test-top-level-shape-visibility.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])

    txBox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is on the slide."

    txBox = slide.shapes.add_textbox(Inches(11), Inches(1), Inches(2), Inches(1))
    txBox.text_frame.text = "This is to the right of the slide."

    presentation.save(filename)

    elements = partition_pptx(filename=filename)

    assert [e.text for e in elements] == ["This is on the slide."]


def test_partition_pptx_grabs_tables():
    elements = partition_pptx(example_doc_path("fake-power-point-table.pptx"))

    assert elements[1].text == (
        "Column 1 Column 2 Column 3 Red Green Blue Purple Orange Yellow Tangerine Pink Aqua"
    )
    assert elements[1].metadata.text_as_html == (
        "<table>"
        "<tr><td>Column 1</td><td>Column 2</td><td>Column 3</td></tr>"
        "<tr><td>Red</td><td>Green</td><td>Blue</td></tr>"
        "<tr><td>Purple</td><td>Orange</td><td>Yellow</td></tr>"
        "<tr><td>Tangerine</td><td>Pink</td><td>Aqua</td></tr>"
        "</table>"
    )
    assert elements[1].metadata.filename == "fake-power-point-table.pptx"


def test_partition_pptx_preserves_merged_table_cells(tmp_path: pathlib.Path):
    filename = str(tmp_path / "merged-table.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(3, 3, Inches(1), Inches(1), Inches(6), Inches(2)).table
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(0, 0).text = "horizontal"
    table.cell(0, 2).text = "right"
    table.cell(1, 0).merge(table.cell(2, 0))
    table.cell(1, 0).text = "vertical"
    # A producer can store text in a covered cell after the merge.
    table.cell(2, 0).text = "covered"
    table.cell(1, 1).text = "middle"
    table.cell(1, 2).text = "r1"
    table.cell(2, 1).text = "bottom"
    table.cell(2, 2).text = "r2"
    presentation.save(filename)

    (element,) = partition_pptx(filename)

    assert isinstance(element, Table)
    assert element.text == "horizontal right vertical middle r1 covered bottom r2"
    assert element.metadata.text_as_html == (
        '<table><tr><td colspan="2">horizontal</td><td>right</td></tr>'
        '<tr><td rowspan="2">vertical</td><td>middle</td><td>r1</td></tr>'
        "<tr><td>bottom</td><td>r2</td></tr></table>"
    )


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_pptx_keeps_table_with_only_covered_text(
    tmp_path: pathlib.Path, infer_table_structure: bool
):
    filename = str(tmp_path / "covered-text.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(1, 2, Inches(1), Inches(1), Inches(4), Inches(1)).table
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(0, 1).text = "covered\ntext"
    presentation.save(filename)

    (element,) = partition_pptx(filename, infer_table_structure=infer_table_structure)

    assert isinstance(element, Table)
    assert element.text == "covered text"
    expected_html = '<table><tr><td colspan="2"/></tr></table>' if infer_table_structure else None
    assert element.metadata.text_as_html == expected_html


def test_partition_pptx_preserves_covered_text_when_splitting_table(tmp_path: pathlib.Path):
    filename = str(tmp_path / "chunked-table.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(1, 2, Inches(1), Inches(1), Inches(4), Inches(1)).table
    table.cell(0, 0).merge(table.cell(0, 1))
    text = " ".join(f"word{i}" for i in range(40))
    table.cell(0, 1).text = text
    presentation.save(filename)

    chunks = partition_pptx(filename, chunking_strategy="basic", max_characters=100)

    assert len(chunks) > 1
    assert " ".join(chunk.text for chunk in chunks) == text
    assert all(chunk.metadata.text_as_html is None for chunk in chunks)


def test_partition_pptx_preserves_html_when_splitting_multi_row_table(tmp_path: pathlib.Path):
    filename = str(tmp_path / "multi-row-table.pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(3, 2, Inches(1), Inches(1), Inches(4), Inches(2)).table
    for row_idx, (col1, col2) in enumerate(
        [("Header", "Value"), ("alpha " * 8, "1"), ("beta " * 8, "2")]
    ):
        table.cell(row_idx, 0).text = col1.strip()
        table.cell(row_idx, 1).text = col2
    presentation.save(filename)

    chunks = partition_pptx(filename, chunking_strategy="basic", max_characters=80)

    assert len(chunks) > 1
    assert all(chunk.metadata.text_as_html is not None for chunk in chunks)


@pytest.mark.parametrize("infer_table_structure", [True, False])
def test_partition_pptx_infer_table_structure(infer_table_structure: bool):
    elements = partition_pptx(
        example_doc_path("fake-power-point-table.pptx"), infer_table_structure=infer_table_structure
    )
    table_element_has_text_as_html_field = (
        hasattr(elements[1].metadata, "text_as_html")
        and elements[1].metadata.text_as_html is not None
    )
    assert table_element_has_text_as_html_field == infer_table_structure


def test_partition_pptx_malformed():
    elements = partition_pptx(example_doc_path("fake-power-point-malformed.pptx"))

    assert elements[0].text == "Problem Date Placeholder"
    assert elements[1].text == "Test Slide"
    for element in elements:
        assert element.metadata.filename == "fake-power-point-malformed.pptx"


# == image sub-partitioning behaviors =====================================================


@pytest.mark.parametrize("kind", ["table", "picture"])
@pytest.mark.parametrize("include_off_slide_shapes", [False, True])
@pytest.mark.parametrize(
    ("left", "top", "visible"),
    [
        (-2, 1, False),
        (-1.1, 1, False),
        (9.1, 1, False),
        (1, 7.1, False),
        (-1, 1, True),
        (0, 0, True),
    ],
)
def test_partition_pptx_applies_visibility_to_tables_and_pictures(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    include_off_slide_shapes: bool,
    left: float,
    top: float,
    visible: bool,
):
    """Serialized non-text shapes obey the same visible-area policy as text boxes."""
    filename = tmp_path / "nontext-visibility.pptx"
    presentation = pptx.Presentation()
    presentation.slide_width = Inches(10)
    presentation.slide_height = Inches(7.5)
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    picture_calls: list[str] = []

    class RecordingPicturePartitioner:
        @classmethod
        def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
            picture_calls.append(picture.name)
            yield Image(picture.name, metadata=opts.text_metadata())

    monkeypatch.setattr(
        PptxPartitionerOptions, "_PicturePartitionerCls", RecordingPicturePartitioner
    )
    if kind == "table":
        shape = slide.shapes.add_table(1, 1, Inches(left), Inches(top), Inches(2), Inches(2))
        shape.table.cell(0, 0).text = "Table content"
        expected_text = "Table content"
    else:
        image = io.BytesIO()
        PILImage.new("RGB", (2, 2)).save(image, format="PNG")
        image.seek(0)
        shape = slide.shapes.add_picture(image, Inches(left), Inches(top), Inches(2), Inches(2))
        shape.name = "Picture content"
        expected_text = "Picture content"
    presentation.save(str(filename))

    elements = partition_pptx(
        filename=str(filename), include_off_slide_shapes=include_off_slide_shapes
    )

    accepted = visible or include_off_slide_shapes
    assert [element.text for element in elements] == ([expected_text] if accepted else [])
    assert picture_calls == ([expected_text] if kind == "picture" and accepted else [])
    if accepted:
        assert isinstance(elements[0], Table if kind == "table" else Image)
        assert elements[0].metadata.page_number == 1
        assert elements[0].metadata.filename == filename.name
        if kind == "table":
            assert "Table content" in elements[0].metadata.text_as_html


def test_partition_pptx_generates_no_Image_elements_by_default():
    assert partition_pptx(example_doc_path("picture.pptx")) == []


def test_partition_pptx_uses_registered_picture_partitioner():
    class FakePicturePartitioner:
        @classmethod
        def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
            image_hash = hashlib.sha1(picture.image.blob).hexdigest()
            yield Image(f"Image with hash {image_hash}, strategy: {opts.strategy}")

    register_picture_partitioner(FakePicturePartitioner)

    elements = partition_pptx(example_doc_path("picture.pptx"))

    assert len(elements) == 1
    image = elements[0]
    assert type(image) is Image
    assert image.text == "Image with hash b0a1e6cf904691e6fa42bd9e72acc2b05280dc86, strategy: fast"


def _wrap_in_alternate_content(shape: Any, equation: bool = True) -> None:
    """Wrap the `shape` XML element in `mc:AlternateContent` the way PowerPoint saves it.

    The fallback PowerPoint writes for a shape with an equation is a copy that shows a picture of
    the shape and has a single space as its text. With `equation`, one is added to the end of the
    first paragraph of `shape`.
    """
    if equation:
        shape.find(f".//{qn('a:p')}").append(
            parse_xml(
                '<a14:m xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main">'
                '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
                "<m:r><m:t>E=mc^2</m:t></m:r></m:oMath></a14:m>"
            )
        )
    wrapper = parse_xml(
        f"<ve:AlternateContent {nsdecls('ve')}>"
        '<ve:Choice xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main"'
        ' Requires="a14"/><ve:Fallback/></ve:AlternateContent>'
    )
    shape.addprevious(wrapper)
    choice, fallback = wrapper
    substitute = copy.deepcopy(shape)
    for text in substitute.iter(qn("a:t")):
        text.text = " "
    choice.append(shape)
    fallback.append(substitute)


def test_partition_pptx_reads_a_text_box_and_title_that_contain_an_equation(
    tmp_path: pathlib.Path,
):
    filename = str(tmp_path / "test-equations.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    title_shape = slide.shapes.title
    assert title_shape is not None
    title_shape.text = "Mass and energy"
    before = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1))
    before.text_frame.text = "This text box comes first."
    wrapped = slide.shapes.add_textbox(Inches(1), Inches(3), Inches(5), Inches(1))
    wrapped.text_frame.text = "Energy at rest is given by "
    wrapped.text_frame.add_paragraph().text = "Here c is the speed of light."
    after = slide.shapes.add_textbox(Inches(1), Inches(4), Inches(5), Inches(1))
    after.text_frame.text = "This text box comes last."
    _wrap_in_alternate_content(title_shape._element)
    _wrap_in_alternate_content(wrapped._element)
    prs.save(filename)

    elements = partition_pptx(filename)

    assert [e.text for e in elements] == [
        "Mass and energy",
        "This text box comes first.",
        "Energy at rest is given by ",
        "Here c is the speed of light.",
        "This text box comes last.",
    ]
    assert isinstance(elements[0], Title)
    assert elements[0].metadata.category_depth == 0


def test_partition_pptx_reads_a_table_that_contains_an_equation(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-equation-table.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    frame = slide.shapes.add_table(1, 2, Inches(1), Inches(1), Inches(6), Inches(1))
    frame.table.cell(0, 0).text = "Rest energy"
    frame.table.cell(0, 1).text = "in joules"
    _wrap_in_alternate_content(frame._element)
    prs.save(filename)

    elements = partition_pptx(filename)

    assert [(type(e), e.text) for e in elements] == [(Table, "Rest energy in joules")]


@pytest.mark.parametrize("wrap_group", [True, False])
def test_partition_pptx_reads_alternate_content_with_group_shapes(
    tmp_path: pathlib.Path, wrap_group: bool
):
    """The wrapper can be around a group or around one of the shapes in a group."""
    filename = str(tmp_path / "test-equation-group.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    # -- on the slide only when the group transform is applied --
    visible = slide.shapes.add_textbox(Inches(21), Inches(21), Inches(4), Inches(1))
    visible.text_frame.text = "This text box is in a group."
    parked = slide.shapes.add_textbox(Inches(60), Inches(21), Inches(4), Inches(1))
    parked.text_frame.text = "This text box is off the slide."
    group = _add_group(
        slide.shapes._spTree,
        [visible._element, parked._element],
        offset=(0, 0),
        extent=(Inches(6), Inches(6)),
        child_offset=(Inches(20), Inches(20)),
        child_extent=(Inches(6), Inches(6)),
        shape_id=10,
    )
    for shape in [group] if wrap_group else [visible._element, parked._element]:
        _wrap_in_alternate_content(shape)
    prs.save(filename)

    assert [e.text for e in partition_pptx(filename)] == ["This text box is in a group."]


def test_partition_pptx_uses_the_fallback_picture_of_a_shape_it_cannot_read(
    mocker: MockFixture, tmp_path: pathlib.Path
):
    """An ink drawing is a `p:contentPart` that python-pptx does not read as a shape."""

    class FakePicturePartitioner:
        @classmethod
        def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
            yield Image(hashlib.sha1(picture.image.blob).hexdigest())

    mocker.patch.object(PptxPartitionerOptions, "_PicturePartitionerCls", FakePicturePartitioner)
    filename = str(tmp_path / "test-ink.pptx")
    prs = pptx.Presentation(example_doc_path("picture.pptx"))
    (picture,) = prs.slides[0].shapes
    _wrap_in_alternate_content(picture._element, equation=False)
    choice = prs.slides[0].shapes._spTree.find(f".//{qn('ve:Choice')}")
    choice.replace(choice[0], parse_xml(f"<p:contentPart {nsdecls('p')}/>"))
    prs.save(filename)

    assert [e.text for e in partition_pptx(filename)] == [
        "b0a1e6cf904691e6fa42bd9e72acc2b05280dc86"
    ]


def test_partition_pptx_reads_text_grouped_with_an_ink_drawing(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-ink-group.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    text_box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    text_box.text_frame.text = "This text box has ink on it."
    extent = (Inches(6), Inches(6))
    group = _add_group(
        slide.shapes._spTree,
        [text_box._element],
        offset=(0, 0),
        extent=extent,
        child_offset=(0, 0),
        child_extent=extent,
        shape_id=10,
    )
    group.append(parse_xml(f"<p:contentPart {nsdecls('p')}/>"))
    _wrap_in_alternate_content(group, equation=False)
    prs.save(filename)

    assert [e.text for e in partition_pptx(filename)] == ["This text box has ink on it."]


def test_partition_pptx_reads_a_chart_in_alternate_content(tmp_path: pathlib.Path):
    filename = str(tmp_path / "test-wrapped-chart.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["East"]
    data.add_series("Sales", (3,))
    frame = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(4), data
    )
    _wrap_in_alternate_content(frame._element, equation=False)
    prs.save(filename)

    (table,) = partition_pptx(filename)

    assert isinstance(table, Table)
    assert "East" in table.text
    assert "Sales" in table.text


_DGM_URI = "http://schemas.openxmlformats.org/drawingml/2006/diagram"


def _smart_art_point(point_id: str, *paragraphs: str, type_: str = "node") -> str:
    """The XML of a SmartArt point, where each of `paragraphs` is the content of an `a:p`."""
    text = "".join(f"<a:p>{p}</a:p>" for p in paragraphs) or "<a:p/>"
    return (
        f'<dgm:pt modelId="{point_id}" type="{type_}"><dgm:prSet/><dgm:spPr/>'
        f"<dgm:t><a:bodyPr/><a:lstStyle/>{text}</dgm:t></dgm:pt>"
    )


def _run(text: str, rPr: str = "") -> str:
    return f"<a:r>{rPr}<a:t>{text}</a:t></a:r>"


def _smart_art_connection(parent: str, child: str, order: object, attrs: str = "") -> str:
    return (
        f'<dgm:cxn modelId="{parent}-{child}" srcId="{parent}" destId="{child}"'
        f' srcOrd="{order}" destOrd="0" {attrs}/>'
    )


def _add_smart_art(slide: Any, points: list[str], connections: list[str], left: int = 0) -> Any:
    """Add a SmartArt graphic to `slide` the way PowerPoint stores it, and return its data part."""
    data_part = Part(
        PackURI("/ppt/diagrams/data1.xml"),
        CT.DML_DIAGRAM_DATA,
        slide.part.package,
        (
            f"<dgm:dataModel xmlns:dgm='{_DGM_URI}' {nsdecls('a', 'r')}>"
            f"<dgm:ptLst>{''.join(points)}</dgm:ptLst>"
            f"<dgm:cxnLst>{''.join(connections)}</dgm:cxnLst>"
            f"</dgm:dataModel>"
        ).encode(),
    )
    rel_id = slide.part.relate_to(data_part, RT.DIAGRAM_DATA)
    slide.shapes._spTree.append(
        parse_xml(
            f"<p:graphicFrame {nsdecls('p', 'a', 'r')}>"
            f'<p:nvGraphicFramePr><p:cNvPr id="4" name="Diagram 3"/><p:cNvGraphicFramePr/><p:nvPr/>'
            f"</p:nvGraphicFramePr>"
            f'<p:xfrm><a:off x="{left}" y="0"/><a:ext cx="4000000" cy="3000000"/></p:xfrm>'
            f'<a:graphic><a:graphicData uri="{_DGM_URI}">'
            f'<dgm:relIds xmlns:dgm="{_DGM_URI}" r:dm="{rel_id}"/>'
            f"</a:graphicData></a:graphic></p:graphicFrame>"
        )
    )
    return data_part


def _saved(prs: Any) -> io.BytesIO:
    file = io.BytesIO()
    prs.save(file)
    file.seek(0)
    return file


def test_partition_pptx_reads_smart_art_in_outline_order():
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    # -- neither the points nor the connections are stored in reading order --
    _add_smart_art(
        slide,
        points=[
            _smart_art_point("ship", _run("Ship")),
            _smart_art_point("tests", _run("Run the tests"), _run("Fix what fails")),
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("placeholder"),
            _smart_art_point("code", _run("Write the code")),
            _smart_art_point("build", _run("Build")),
        ],
        connections=[
            _smart_art_connection("doc", "placeholder", 2),
            _smart_art_connection("build", "tests", 1),
            _smart_art_connection("doc", "ship", 1),
            _smart_art_connection("ship", "shape", 0, 'type="presOf"'),
            _smart_art_connection("build", "code", 0),
            _smart_art_connection("doc", "build", 0),
        ],
    )
    text_box = slide.shapes.add_textbox(0, Inches(5), Inches(4), Inches(1))
    text_box.text_frame.text = "This text is below the graphic."

    elements = partition_pptx(file=_saved(prs))

    assert [(type(e), e.text, e.metadata.category_depth) for e in elements] == [
        (ListItem, "Build", 0),
        (ListItem, "Write the code", 1),
        (ListItem, "Run the tests", 1),
        (ListItem, "Fix what fails", 1),
        (ListItem, "Ship", 0),
        (NarrativeText, "This text is below the graphic.", 0),
    ]
    assert elements[1].metadata.parent_id == elements[0].id
    assert all(e.metadata.page_number == 1 for e in elements)


def test_partition_pptx_reads_smart_art_text_on_connections():
    """An organization chart can have a name on a point and the job title on its connection."""
    prs = pptx.Presentation()
    _add_smart_art(
        prs.slides.add_slide(prs.slide_layouts[6]),
        points=[
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("p1", _run("Director")),
            _smart_art_point("t1", _run("Head of Research"), type_="sibTrans"),
            _smart_art_point("a2", _run("reports to"), type_="parTrans"),
            _smart_art_point("p2", _run("Analyst")),
        ],
        connections=[
            _smart_art_connection("doc", "p1", 0, 'sibTransId="t1"'),
            _smart_art_connection("p1", "p2", 0, 'parTransId="a2"'),
        ],
    )

    elements = partition_pptx(file=_saved(prs))

    assert [(e.text, e.metadata.category_depth) for e in elements] == [
        ("Director", 0),
        ("Head of Research", 1),
        ("reports to", 1),
        ("Analyst", 1),
    ]
    director = elements[0]
    assert [e.metadata.parent_id for e in elements] == [None] + [director.id] * 3


def test_partition_pptx_keeps_links_and_emphasis_in_smart_art():
    prs = pptx.Presentation()
    link = '<a:rPr b="1"><a:hlinkClick r:id="rId1"/></a:rPr>'
    data_part = _add_smart_art(
        prs.slides.add_slide(prs.slide_layouts[6]),
        points=[
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("p1", _run("Read") + "<a:br/>" + _run("the guide", link)),
        ],
        connections=[_smart_art_connection("doc", "p1", 0)],
    )
    data_part.relate_to("https://example.com/guide", RT.HYPERLINK, is_external=True)

    (element,) = partition_pptx(file=_saved(prs))

    assert element.text == "Read\nthe guide"
    assert element.metadata.links == [
        {"text": "the guide", "url": "https://example.com/guide", "start_index": 5}
    ]
    assert element.metadata.emphasized_text_contents == ["the guide"]


def test_partition_pptx_reads_smart_art_with_an_equation():
    """PowerPoint wraps the whole graphic, and each point that has an equation, in a choice."""
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice = _smart_art_point("area")
    fallback = _smart_art_point("area", _run("A=πr^2"))
    _add_smart_art(
        slide,
        points=[
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("circle", _run("Circle")),
            f"<ve:AlternateContent {nsdecls('ve')}><ve:Choice>{choice}</ve:Choice>"
            f"<ve:Fallback>{fallback}</ve:Fallback></ve:AlternateContent>",
        ],
        connections=[
            _smart_art_connection("doc", "circle", 0),
            _smart_art_connection("circle", "area", 0),
        ],
    )
    _wrap_in_alternate_content(slide.shapes._spTree[-1], equation=False)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["Circle", "A=πr^2"]


@pytest.mark.parametrize(("include", "expected"), [(False, []), (True, ["Draft"])])
def test_partition_pptx_treats_off_slide_smart_art_like_other_shapes(
    include: bool, expected: list[str]
):
    prs = pptx.Presentation()
    _add_smart_art(
        prs.slides.add_slide(prs.slide_layouts[6]),
        points=[_smart_art_point("doc", type_="doc"), _smart_art_point("p1", _run("Draft"))],
        connections=[_smart_art_connection("doc", "p1", 0)],
        left=Inches(20),
    )

    elements = partition_pptx(file=_saved(prs), include_off_slide_shapes=include)

    assert [e.text for e in elements] == expected


@pytest.mark.parametrize(
    "problem",
    [
        "missing part",
        "not XML",
        "bad order",
        "run with no text",
        "bad bold value",
        "no position",
        "bad position",
        "bad size",
        "huge size",
    ],
)
def test_partition_pptx_skips_malformed_smart_art(problem: str, caplog: pytest.LogCaptureFixture):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    paragraph = {
        "run with no text": "<a:r/>",
        "bad bold value": _run("One", '<a:rPr b="yes"/>'),
    }.get(problem, _run("One"))
    data_part = _add_smart_art(
        slide,
        points=[_smart_art_point("doc", type_="doc"), _smart_art_point("p1", paragraph)],
        connections=[_smart_art_connection("doc", "p1", "x" if problem == "bad order" else 0)],
    )
    if problem == "not XML":
        data_part.blob = b"<dgm:dataModel"
    elif problem == "missing part":
        rel_ids = slide.shapes._spTree.find(f".//{{{_DGM_URI}}}relIds")
        rel_ids.set(qn("r:dm"), "rId99")
    elif problem == "no position":
        frame = slide.shapes._spTree[-1]
        frame.remove(frame.find(qn("p:xfrm")))
    elif problem == "bad position":
        slide.shapes._spTree[-1].find(f".//{qn('a:off')}").set("y", "top")
    elif problem == "bad size":
        slide.shapes._spTree[-1].find(f".//{qn('a:ext')}").set("cx", "wide")
    elif problem == "huge size":
        slide.shapes._spTree[-1].find(f".//{qn('a:ext')}").set("cx", "9" * 400)
    text_box = slide.shapes.add_textbox(0, Inches(5), Inches(4), Inches(1))
    text_box.text_frame.text = "This text is below the graphic."

    elements = partition_pptx(file=_saved(prs))

    assert [e.text for e in elements] == ["This text is below the graphic."]
    assert "Skipping malformed PPTX SmartArt" in caplog.text


def test_partition_pptx_reads_smart_art_with_a_loop_once():
    prs = pptx.Presentation()
    _add_smart_art(
        prs.slides.add_slide(prs.slide_layouts[6]),
        points=[
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("p1", _run("One")),
            _smart_art_point("p2", _run("Two")),
        ],
        connections=[
            _smart_art_connection("doc", "p1", 0),
            _smart_art_connection("p1", "p2", 0),
            _smart_art_connection("p2", "p1", 0),
        ],
    )

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["One", "Two"]


def _presentation_with_the_same_smart_art(frames_per_slide: list[int]) -> io.BytesIO:
    """A slide for each of `frames_per_slide`, all showing one graphic with "One" and "Two"."""
    prs = pptx.Presentation()
    slides = [prs.slides.add_slide(prs.slide_layouts[6]) for _ in frames_per_slide]
    data_part = _add_smart_art(
        slides[0],
        points=[
            _smart_art_point("doc", type_="doc"),
            _smart_art_point("p1", _run("One")),
            _smart_art_point("p2", _run("Two")),
        ],
        connections=[_smart_art_connection("doc", "p1", 0), _smart_art_connection("p1", "p2", 0)],
    )
    frame = slides[0].shapes._spTree[-1]
    slides[0].shapes._spTree.remove(frame)
    for slide, count in zip(slides, frames_per_slide):
        rel_id = slide.part.relate_to(data_part, RT.DIAGRAM_DATA)
        for _ in range(count):
            copied_frame = copy.deepcopy(frame)
            copied_frame.find(f".//{{{_DGM_URI}}}relIds").set(qn("r:dm"), rel_id)
            slide.shapes._spTree.append(copied_frame)
    return _saved(prs)


def test_partition_pptx_reads_smart_art_shared_by_several_frames_once(mocker: MockFixture):
    parse = mocker.patch("unstructured.partition.pptx.parse_xml", wraps=parse_xml)

    elements = partition_pptx(
        file=_presentation_with_the_same_smart_art([2, 1]), include_page_breaks=False
    )

    assert [(e.text, e.metadata.page_number) for e in elements] == [
        ("One", 1),
        ("Two", 1),
        ("One", 1),
        ("Two", 1),
        ("One", 2),
        ("Two", 2),
    ]
    assert [e.metadata.parent_id for e in elements[1::2]] == [e.id for e in elements[::2]]
    assert len({e.id for e in elements}) == 6
    assert parse.call_count == 1


@pytest.mark.parametrize(
    ("limit", "value"), [("_MAX_SMART_ART_PARAGRAPHS", 5), ("_MAX_SMART_ART_CHARS", 3 * 5 + 1)]
)
def test_partition_pptx_limits_the_smart_art_text_of_a_presentation(
    limit: str, value: int, mocker: MockFixture, caplog: pytest.LogCaptureFixture
):
    mocker.patch(f"unstructured.partition.pptx.{limit}", value)

    elements = partition_pptx(
        file=_presentation_with_the_same_smart_art([2, 2]), include_page_breaks=False
    )

    assert [e.text for e in elements] == ["One", "Two", "One", "Two", "One"]
    assert caplog.text.count("SmartArt text exceeding presentation budget") == 1


@pytest.mark.parametrize(
    ("limit", "value"), [("_MAX_SMART_ART_PARAGRAPHS", 2), ("_MAX_SMART_ART_CHARS", 3 + 3 + 4)]
)
def test_partition_pptx_stops_reading_smart_art_at_the_limit(
    limit: str, value: int, mocker: MockFixture, caplog: pytest.LogCaptureFixture
):
    mocker.patch(f"unstructured.partition.pptx.{limit}", value)
    prs = pptx.Presentation()
    # -- the last paragraph is malformed, so the graphic is skipped when it is read to the end --
    paragraphs = [_run("One"), _run("Two"), _run("Three"), _run("Four"), "<a:r/>"]
    _add_smart_art(
        prs.slides.add_slide(prs.slide_layouts[6]),
        points=[_smart_art_point("doc", type_="doc"), _smart_art_point("p1", *paragraphs)],
        connections=[_smart_art_connection("doc", "p1", 0)],
    )

    elements = partition_pptx(file=_saved(prs))

    assert [e.text for e in elements] == ["One", "Two"]
    assert caplog.text.count("SmartArt text exceeding presentation budget") == 1


@pytest.mark.parametrize(
    ("limit", "value"), [("_MAX_SMART_ART_PARAGRAPHS", 1), ("_MAX_SMART_ART_CHARS", 3)]
)
def test_partition_pptx_does_not_read_smart_art_after_the_limit(
    limit: str, value: int, mocker: MockFixture, caplog: pytest.LogCaptureFixture
):
    mocker.patch(f"unstructured.partition.pptx.{limit}", value)
    parse = mocker.patch("unstructured.partition.pptx.parse_xml", wraps=parse_xml)
    prs = pptx.Presentation()
    for number, text in enumerate(["One", "Two"], start=1):
        data_part = _add_smart_art(
            prs.slides.add_slide(prs.slide_layouts[6]),
            points=[_smart_art_point("doc", type_="doc"), _smart_art_point("p1", _run(text))],
            connections=[_smart_art_connection("doc", "p1", 0)],
        )
        data_part.partname = PackURI(f"/ppt/diagrams/data{number}.xml")

    elements = partition_pptx(file=_saved(prs), include_page_breaks=False)

    assert [e.text for e in elements] == ["One"]
    assert parse.call_count == 1
    assert caplog.text.count("SmartArt text exceeding presentation budget") == 1


@pytest.fixture
def fake_picture_partitioner(mocker: MockFixture) -> None:
    class FakePicturePartitioner:
        @classmethod
        def iter_elements(cls, picture: Picture, opts: PptxPartitionerOptions) -> Iterator[Element]:
            assert len(picture.image.blob) > 0
            assert picture._element.getparent().tag != qn("ve:Fallback")
            yield Image("fallback picture")

    mocker.patch.object(PptxPartitionerOptions, "_PicturePartitionerCls", FakePicturePartitioner)


def _add_smart_art_with_fallback(slide: Any, number: int, *paragraphs: str, left: int = 0) -> Any:
    """Add a SmartArt graphic wrapped in `mc:AlternateContent` with a picture as its fallback."""
    data_part = _add_smart_art(
        slide,
        points=[_smart_art_point("doc", type_="doc"), _smart_art_point("p1", *paragraphs)],
        connections=[_smart_art_connection("doc", "p1", 0)],
        left=left,
    )
    data_part.partname = PackURI(f"/ppt/diagrams/data{number}.xml")
    _wrap_in_alternate_content(slide.shapes._spTree[-1], equation=False)
    wrapper = slide.shapes._spTree[-1]
    picture = slide.shapes.add_picture(example_doc_path("img/english-and-korean.png"), left, 0)
    wrapper[-1][:] = [picture._element]
    return wrapper


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize(
    ("paragraph", "max_chars", "expected"),
    [
        (_run("One"), 3, ["One"]),
        (_run("One"), 2, ["fallback picture"]),
        (_run("One"), 0, ["fallback picture"]),
        ("", 3, ["fallback picture"]),
        ("<a:r/>", 3, ["fallback picture"]),
    ],
    ids=["readable", "too long", "limit reached", "empty", "malformed"],
)
def test_partition_pptx_uses_the_fallback_picture_of_smart_art_without_text(
    paragraph: str, max_chars: int, expected: list[str], mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_CHARS", max_chars)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _add_smart_art_with_fallback(slide, 1, paragraph)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize(
    ("lefts", "expected"),
    [((0, 100), ["One", "fallback picture"]), ((100, 0), ["Two", "fallback picture"])],
)
def test_partition_pptx_applies_the_smart_art_limit_in_shape_order(
    lefts: tuple[int, int], expected: list[str], mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 1)
    parse = mocker.patch("unstructured.partition.pptx.parse_xml", wraps=parse_xml)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _add_smart_art_with_fallback(slide, 1, _run("One"), left=lefts[0])
    _add_smart_art_with_fallback(slide, 2, _run("Two"), left=lefts[1])

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected
    assert parse.call_count == 1


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("in_choice", [False, True])
def test_partition_pptx_applies_the_smart_art_limit_in_shape_order_around_a_choice(
    in_choice: bool, mocker: MockFixture
):
    """A choice with several graphics does not get the text of the last one before its turn."""
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 1)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice, _ = wrapper = _add_smart_art_with_fallback(slide, 1, "")
    last = _add_smart_art_with_fallback(slide, 2, _run("Last"), left=200)
    choice.extend(last[0])
    slide.shapes._spTree.remove(last)
    second = _add_smart_art_with_fallback(slide, 3, _run("Second"), left=100)
    if in_choice:
        textbox = slide.shapes.add_textbox(300, 0, Inches(1), Inches(1))
        textbox.text_frame.text = "Label"
        outer = copy.deepcopy(second)
        wrapper.addprevious(outer)
        outer[0][:] = [wrapper, second, textbox._element]

    texts = [e.text for e in partition_pptx(file=_saved(prs))]

    assert texts == ["fallback picture", "Second"] + (["Label"] if in_choice else [])


@pytest.mark.usefixtures("fake_picture_partitioner")
def test_partition_pptx_uses_the_fallback_picture_when_shared_smart_art_no_longer_fits(
    mocker: MockFixture,
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_CHARS", 4)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _add_smart_art_with_fallback(slide, 1, _run("One"))
    # -- the second graphic refers to the data part of the first one --
    _add_smart_art_with_fallback(slide, 2, _run("Two"), left=100)
    first, second = slide.shapes._spTree.iter(f"{{{_DGM_URI}}}relIds")
    second.set(qn("r:dm"), first.get(qn("r:dm")))

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["One", "fallback picture"]


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize(
    ("paragraph", "max_chars"),
    [("", 3), ("<a:r/>", 3), (_run("One"), 2)],
    ids=["empty", "malformed", "too long"],
)
def test_partition_pptx_uses_the_next_choice_when_smart_art_has_no_text(
    paragraph: str, max_chars: int, mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_CHARS", max_chars)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice, _ = wrapper = _add_smart_art_with_fallback(slide, 1, paragraph)
    textbox = slide.shapes.add_textbox(0, 0, Inches(1), Inches(1))
    textbox.text_frame.text = "Next choice"
    next_choice = copy.deepcopy(choice)
    next_choice[:] = [textbox._element]
    wrapper.insert(1, next_choice)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["Next choice"]


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize(
    ("paragraph", "expected"), [("", ["fallback picture"]), (_run("Two"), ["Two"])]
)
def test_partition_pptx_decides_once_for_all_smart_art_in_a_choice(
    paragraph: str, expected: list[str]
):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice, _ = _add_smart_art_with_fallback(slide, 1, "")
    other = _add_smart_art_with_fallback(slide, 2, paragraph, left=100)
    choice.extend(other[0])
    slide.shapes._spTree.remove(other)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("first", ["SmartArt", "text box"])
def test_partition_pptx_does_not_count_smart_art_in_a_choice_that_is_not_used(
    first: str, mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 2)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice, _ = wrapper = _add_smart_art_with_fallback(slide, 1, "")
    if first == "SmartArt":
        shape = _add_smart_art_with_fallback(slide, 2, _run("First"))
        choice.extend(shape[0])
        choice.append(copy.deepcopy(choice[0]))
        slide.shapes._spTree.remove(shape)
    else:
        textbox = slide.shapes.add_textbox(0, 0, Inches(1), Inches(1))
        textbox.text_frame.text = "First"
        choice.append(textbox._element)
    other = _add_smart_art_with_fallback(slide, 3, _run("Not used"), _run("Not used"))
    wrapper.insert(1, other[0])
    slide.shapes._spTree.remove(other)
    _add_smart_art_with_fallback(slide, 4, _run("Last"), left=100)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["First", "Last"]


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("position", [None, "left", "12px", "infin"])
@pytest.mark.parametrize(
    ("broken", "expected"),
    [("first choice", ["Two"]), ("second choice", ["One"]), ("fallback", ["One"])],
)
def test_partition_pptx_ignores_a_broken_position_in_a_part_that_is_not_used(
    broken: str, expected: list[str], position: str | None
):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    wrapper = _add_smart_art_with_fallback(slide, 1, _run("One"))
    other = _add_smart_art_with_fallback(slide, 2, _run("Two"))
    slide.shapes._spTree.remove(other)
    if broken == "fallback":
        wrapper[-1].extend(other[0])
        frame = wrapper[-1][-1]
    else:
        wrapper.insert(1, other[0])
        frame = wrapper[0 if broken == "first choice" else 1][0]
    if position is None:
        frame.remove(frame.find(qn("p:xfrm")))
    else:
        frame.find(f"{qn('p:xfrm')}/{qn('a:off')}").set("x", position)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("offset", ["12px", "infin"])
@pytest.mark.parametrize("axis", ["x", "y"])
def test_partition_pptx_uses_the_fallback_picture_of_empty_smart_art_with_a_broken_position(
    axis: str, offset: str
):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    wrapper = _add_smart_art_with_fallback(slide, 1, "")
    wrapper.find(f".//{qn('a:off')}").set(axis, offset)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["fallback picture"]


@pytest.mark.usefixtures("fake_picture_partitioner")
def test_partition_pptx_reads_a_later_choice_only_after_the_one_before_it(mocker: MockFixture):
    """Also when the later one is higher up on the slide, or here further to the left."""
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 1)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    wrapper = _add_smart_art_with_fallback(slide, 1, "", left=200)
    later = _add_smart_art_with_fallback(slide, 2, _run("Later choice"), left=0)
    wrapper.insert(1, later[0])
    slide.shapes._spTree.remove(later)
    _add_smart_art_with_fallback(slide, 3, _run("Other graphic"), left=100)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == [
        "Other graphic",
        "fallback picture",
    ]


@pytest.mark.usefixtures("fake_picture_partitioner")
def test_partition_pptx_uses_the_outer_fallback_picture_when_the_inner_one_is_missing():
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    inner = _add_smart_art_with_fallback(slide, 1, "")
    outer = copy.deepcopy(inner)
    inner.addprevious(outer)
    outer[0][:] = [inner]
    inner[1].clear()

    assert [e.text for e in partition_pptx(file=_saved(prs))] == ["fallback picture"]


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("in_group", [False, True])
@pytest.mark.parametrize(("paragraph", "expected"), [("", ["One"]), (_run("Draft"), ["One"])])
def test_partition_pptx_does_not_count_off_slide_smart_art(
    paragraph: str, expected: list[str], in_group: bool, mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 1)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    left = 0 if in_group else -Inches(20)
    wrapper = _add_smart_art_with_fallback(slide, 1, paragraph, left=left)
    if in_group:
        size = Inches(10), Inches(10)
        _add_group(
            slide.shapes._spTree,
            [wrapper],
            offset=(-Inches(20), 0),
            extent=size,
            child_offset=(0, 0),
            child_extent=size,
            shape_id=99,
        )
    _add_smart_art_with_fallback(slide, 2, _run("One"), left=100)

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize(("paragraph", "expected"), [("", ["One"]), (_run("Draft"), ["One"])])
def test_partition_pptx_treats_off_slide_smart_art_the_same_when_the_limit_is_reached(
    paragraph: str, expected: list[str], mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 1)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _add_smart_art_with_fallback(slide, 1, _run("One"))
    _add_smart_art_with_fallback(slide, 2, paragraph, left=Inches(20))

    assert [e.text for e in partition_pptx(file=_saved(prs))] == expected


@pytest.mark.usefixtures("fake_picture_partitioner")
def test_partition_pptx_keeps_no_more_smart_art_text_than_the_limit(
    opts_args: dict[str, Any], mocker: MockFixture
):
    mocker.patch("unstructured.partition.pptx._MAX_SMART_ART_PARAGRAPHS", 3)
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    for number in range(1, 5):
        _add_smart_art_with_fallback(slide, number, _run("One"), _run("Two"), left=number)
    opts_args.update(file=_saved(prs), file_path=None)
    partitioner = _PptxPartitioner(PptxPartitionerOptions(**opts_args))

    elements = list(partitioner._iter_presentation_elements())

    assert [e.text for e in elements] == ["One", "Two", "One"] + ["fallback picture"] * 2
    assert [len(kept) for kept in partitioner._smart_art_parts.values()] == [2, 1]


def test_partition_pptx_ignores_fallback_text(tmp_path: pathlib.Path):
    """Text in a fallback can be a notice for older applications, not document content."""
    filename = str(tmp_path / "test-fallback-text.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    notice = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    notice.text_frame.text = "This chart isn't available in your version of PowerPoint."
    _wrap_in_alternate_content(notice._element, equation=False)
    choice, fallback = slide.shapes._spTree.find(qn("ve:AlternateContent"))
    fallback.replace(fallback[0], choice[0])
    prs.save(filename)

    assert partition_pptx(filename) == []


def test_partition_pptx_skips_alternate_content_it_cannot_read(tmp_path: pathlib.Path):
    """`mc:Fallback` is optional."""
    filename = str(tmp_path / "test-no-fallback.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    empty = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    text_box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(4), Inches(1))
    text_box.text_frame.text = "This text box is not wrapped."
    _wrap_in_alternate_content(empty._element)
    wrapper = slide.shapes._spTree.find(qn("ve:AlternateContent"))
    wrapper.remove(wrapper.find(qn("ve:Fallback")))
    prs.save(filename)

    assert [e.text for e in partition_pptx(filename)] == ["This text box is not wrapped."]


# == metadata behaviors ===================================================================


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_pptx_from_file_path_gets_last_modified_from_filesystem(mocker: MockFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    mocker.patch(
        "unstructured.partition.pptx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_pptx(example_doc_path("simple.pptx"))

    assert all(e.metadata.last_modified == filesystem_last_modified for e in elements)


def test_partition_pptx_from_file_gets_last_modified_None():
    with open(example_doc_path("simple.pptx"), "rb") as f:
        elements = partition_pptx(file=f)

    assert all(e.metadata.last_modified is None for e in elements)


def test_partition_pptx_from_file_path_prefers_metadata_last_modified(mocker: MockFixture):
    filesystem_last_modified = "2024-05-01T15:37:28"
    metadata_last_modified = "2020-07-05T09:24:28"
    mocker.patch(
        "unstructured.partition.pptx.get_last_modified_date", return_value=filesystem_last_modified
    )

    elements = partition_pptx(
        example_doc_path("simple.pptx"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_pptx_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("simple.pptx"), "rb") as f:
        elements = partition_pptx(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# -- .metadata.languages -------------------------------------------------------------------------


def test_partition_pptx_element_metadata_has_languages():
    elements = partition_pptx(example_doc_path("fake-power-point.pptx"))
    assert elements[0].metadata.languages == ["eng"]


def test_partition_pptx_respects_detect_language_per_element():
    elements = partition_pptx(
        example_doc_path("language-docs/eng_spa_mult.pptx"), detect_language_per_element=True
    )

    langs = [element.metadata.languages for element in elements]
    # languages other than English and Spanish are detected by this partitioner,
    # so this test is slightly different from the other partition tests
    langs = {element.metadata.languages[0] for element in elements if element.metadata.languages}
    assert "eng" in langs
    assert "spa" in langs


def test_partition_pptx_raises_TypeError_for_invalid_languages():
    with pytest.raises(TypeError):
        partition_pptx(example_doc_path("fake-power-point.pptx"), languages="eng")


# == downstream behaviors =================================================================


def test_partition_pptx_with_json():
    elements = partition_pptx(example_doc_path("fake-power-point.pptx"))
    assert_round_trips_through_JSON(elements)


def test_add_chunking_strategy_by_title_on_partition_pptx():
    filename = example_doc_path("science-exploration-1p.pptx")

    elements = partition_pptx(filename=filename)
    chunk_elements = partition_pptx(filename, chunking_strategy="by_title")
    chunks = chunk_by_title(elements)

    assert chunk_elements != elements
    assert chunk_elements == chunks


def test_partition_pptx_reads_line_breaks_as_newlines(tmp_path: pathlib.Path):
    """A line break (Shift+Enter) reaches the text as a newline, not as a vertical tab."""
    filename = str(tmp_path / "test-line-breaks.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    for text_frame, first, second in (
        (slide.shapes.title.text_frame, "Quarterly", "results"),
        (
            slide.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1)).text_frame,
            "First line",
            "second line",
        ),
        (slide.notes_slide.notes_text_frame, "Note one", "note two"),
    ):
        paragraph = text_frame.paragraphs[0]
        paragraph.add_run().text = first
        paragraph.add_line_break()
        paragraph.add_run().text = second
    prs.save(filename)

    elements = partition_pptx(filename, include_slide_notes=True)

    assert [e.text for e in elements] == [
        "Note one\nnote two",
        "Quarterly\nresults",
        "First line\nsecond line",
    ]


def test_partition_pptx_preserves_line_breaks_in_table_cell_html(tmp_path: pathlib.Path):
    """A line break (Shift+Enter) in a table cell becomes `<br/>` in `text_as_html`."""
    filename = str(tmp_path / "test-table-line-breaks.pptx")
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    table = slide.shapes.add_table(3, 2, Inches(1), Inches(1), Inches(6), Inches(3)).table

    # -- Row 0: Shift+Enter line break vs paragraph break --
    p_br = table.cell(0, 0).text_frame.paragraphs[0]
    p_br.add_run().text = "Line 1"
    p_br.add_line_break()
    p_br.add_run().text = "Line 2"

    tf_para = table.cell(0, 1).text_frame
    tf_para.paragraphs[0].text = "Para 1"
    tf_para.add_paragraph().text = "Para 2"

    # -- Row 1: merged cell with multiple Shift+Enter breaks and HTML characters --
    table.cell(1, 0).merge(table.cell(1, 1))
    p_merged = table.cell(1, 0).text_frame.paragraphs[0]
    p_merged.add_run().text = "a < b"
    p_merged.add_line_break()
    p_merged.add_run().text = "c & d"
    p_merged.add_line_break()
    p_merged.add_run().text = "end"

    # -- Row 2: single-line cells without breaks remain unchanged --
    table.cell(2, 0).text = "Plain"
    table.cell(2, 1).text = "Cell"

    prs.save(filename)

    (element,) = partition_pptx(filename, infer_table_structure=True)

    assert isinstance(element, Table)
    assert element.text == "Line 1 Line 2 Para 1 Para 2 a < b c & d end Plain Cell"
    assert element.metadata.text_as_html == (
        "<table>"
        "<tr><td>Line 1<br/>Line 2</td><td>Para 1<br/>Para 2</td></tr>"
        '<tr><td colspan="2">a &lt; b<br/>c &amp; d<br/>end</td></tr>'
        "<tr><td>Plain</td><td>Cell</td></tr>"
        "</table>"
    )

    (text_only_element,) = partition_pptx(filename, infer_table_structure=False)
    assert text_only_element.text == element.text
    assert text_only_element.metadata.text_as_html is None


def test_partition_pptx_title_shape_detection(tmp_path: pathlib.Path):
    """This tests if the title attribute of a shape is correctly categorized as a title"""
    filename = str(tmp_path / "test-title-shape.pptx")

    # create a fake PowerPoint presentation with a slide containing a title shape
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    title_shape = slide.shapes.title
    assert title_shape is not None
    title_shape.text = (
        "This is a title, it's a bit long so we can make sure it's not narrative text"
    )
    title_shape.text_frame.add_paragraph().text = "this is a subtitle"

    prs.save(filename)

    # partition the PowerPoint presentation and get the first element
    elements = partition_pptx(filename)
    title = elements[0]
    subtitle = elements[1]

    # assert that the first line is a title and has the correct text and depth
    assert isinstance(title, Title)
    assert (
        title.text == "This is a title, it's a bit long so we can make sure it's not narrative text"
    )
    assert title.metadata.category_depth == 0

    # assert that the first line is the subtitle and has the correct text and depth
    assert isinstance(subtitle, Title)
    assert subtitle.text == "this is a subtitle"
    assert subtitle.metadata.category_depth == 1


def test_partition_pptx_level_detection(tmp_path: pathlib.Path):
    """This tests if the level attribute of a paragraph is correctly set as the category depth"""
    filename = str(tmp_path / "test-category-depth.pptx")

    prs = pptx.Presentation()
    blank_slide_layout = prs.slide_layouts[1]

    slide = prs.slides.add_slide(blank_slide_layout)
    shapes = slide.shapes
    title_shape = shapes.title
    assert title_shape is not None
    title_shape.text = (
        "This is a title, it's a bit long so we can make sure it's not narrative text"
    )
    body_shape = shapes.placeholders[1]

    tf = body_shape.text_frame
    tf.text = "this is the root level bullet"

    p = tf.add_paragraph()
    p.text = "this is the level 1 bullet"
    p.level = 1

    p = tf.add_paragraph()
    p.text = "this is the level 2 bullet"
    p.level = 2

    prs.slides[0].shapes

    prs.save(filename)

    # partition the PowerPoint presentation and get the first element
    elements = partition_pptx(filename)

    # NOTE(newelh) - python_pptx does not create full bullet xml, so unstructured will
    #                not detect the paragraphs as bullets. This is fine for now, as
    #                the level attribute is still set correctly, and what we're testing here
    test_cases = [
        (0, Title, "This is a title, it's a bit long so we can make sure it's not narrative text"),
        (0, NarrativeText, "this is the root level bullet"),
        (1, NarrativeText, "this is the level 1 bullet"),
        (2, NarrativeText, "this is the level 2 bullet"),
    ]

    for element, test_case in zip(elements, test_cases):
        assert element.text == test_case[2], f"expected {test_case[2]}, got {element.text}"
        assert isinstance(
            element,
            test_case[1],
        ), f"expected {test_case[1]}, got {type(element).__name__} for {element.text}"
        assert element.metadata.category_depth == test_case[0], (
            f"expected {test_case[0]}, got {element.metadata.category_depth} for {element.text}"
        )


def test_partition_pptx_hierarchy_sample_document():
    """This tests if the hierarchy of the sample document is correctly detected"""
    elements = partition_pptx(example_doc_path("sample-presentation.pptx"))

    test_cases = [
        (0, None, "b2859226ba1f9243fb3f1b2ace889f43"),
        (1, "b2859226ba1f9243fb3f1b2ace889f43", "d13f8827e94541c8b818b0df8f942526"),
        (None, "d13f8827e94541c8b818b0df8f942526", "cbb95b030de22979af6bfa42969c8202"),
        (0, None, "e535f799d1f0e79d6777efa873a16ce1"),
        (1, "e535f799d1f0e79d6777efa873a16ce1", "f02bbfb417ad60daa2ba35080e96262f"),
        (0, "f02bbfb417ad60daa2ba35080e96262f", "414dfce72ea53cd4649176af0d62a4c1"),
        (1, "414dfce72ea53cd4649176af0d62a4c1", "3d45a95c79473a07db4edca5534a7c49"),
        (1, "414dfce72ea53cd4649176af0d62a4c1", "a33333f527851f700ca175acd04b8a2c"),
        (2, "a33333f527851f700ca175acd04b8a2c", "6f1b87689e4da2b0fb865bc5f92d5702"),
        (0, "f02bbfb417ad60daa2ba35080e96262f", "3f58e0be3b8e8b15cba7adc4eae68586"),
        (None, "f02bbfb417ad60daa2ba35080e96262f", "e5de1b503e64da424fb7d8113371e16d"),
        (0, None, "8319096532fe2e55f66c491ea8313150"),
        (0, "8319096532fe2e55f66c491ea8313150", "17a7e78277ab131a627cb4538bab7390"),
        (0, "8319096532fe2e55f66c491ea8313150", "41a9e1d0390f4edd77181142ceae51bc"),
        (1, "41a9e1d0390f4edd77181142ceae51bc", "cbbc78ef38a035fd66f7b030dcf12f66"),
        (1, "41a9e1d0390f4edd77181142ceae51bc", "2a551e3cbe67561debe0da262a294f24"),
        (2, "2a551e3cbe67561debe0da262a294f24", "7a121a056eedb11ac8804d6fd17afc0c"),
        (0, "8319096532fe2e55f66c491ea8313150", "a24a3caf9853702cb73daae23020b7b4"),
        (0, "8319096532fe2e55f66c491ea8313150", "18367f334b5c8c4602ea413ab68ac35b"),
        (0, "8319096532fe2e55f66c491ea8313150", "7f647b1f0f20c3db40c36ab57d9a5550"),
        (1, "7f647b1f0f20c3db40c36ab57d9a5550", "591c24b41b53aba873188a0881d10961"),
        (1, "7f647b1f0f20c3db40c36ab57d9a5550", "6ec455f5f19782facf184886876c9a66"),
        (2, "6ec455f5f19782facf184886876c9a66", "5614b00c3f6bff23ebba1360e10f6428"),
        (0, "8319096532fe2e55f66c491ea8313150", "2f57a8d4182e6fd5bd5842b0a2d9841b"),
        (None, "8319096532fe2e55f66c491ea8313150", "4120066d251ba675ade42e8a167ca61f"),
        (None, "8319096532fe2e55f66c491ea8313150", "efb9d74b4f8be6308c9a9006da994e12"),
        (0, None, "fd08cacbaddafee5cbacc02528536ee5"),
    ]

    # Zip the test cases with the elements
    for element, test_case in zip(elements, test_cases):
        expected_depth, expected_parent_id, expected_id = test_case
        assert element.metadata.category_depth == expected_depth
        assert element.metadata.parent_id == expected_parent_id
        assert element.id == expected_id


# =========================================================================================

# MODULE-LEVEL FIXTURES
# =========================================================================================


@pytest.fixture()
def opts_args() -> dict[str, Any]:
    """All default arguments for `_XlsxPartitionerOptions`.

    Individual argument values can be changed to suit each test. Makes construction of opts more
    compact for testing purposes.
    """
    return {
        "file": None,
        "file_path": None,
        "include_page_breaks": True,
        "include_slide_notes": False,
        "infer_table_structure": True,
        "strategy": "fast",
    }


# =========================================================================================

# ISOLATED UNIT TESTS
# =========================================================================================

# These test components used by `partition_pptx()` in isolation such that all edge cases can be
# exercised.
# =========================================================================================


class DescribePptxPartitionerOptions:
    """Unit-test suite for `unstructured.partition.xlsx.PptxPartitionerOptions` objects."""

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_emit_PageBreak_elements_as_part_of_the_output_element_stream(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["include_page_breaks"] = arg_value
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.include_page_breaks is arg_value

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_partition_content_found_in_slide_notes(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["include_slide_notes"] = arg_value
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.include_slide_notes is arg_value

    @pytest.mark.parametrize("arg_value", [True, False])
    def it_knows_whether_to_include_text_as_html_in_Table_metadata(
        self, arg_value: bool, opts_args: dict[str, Any]
    ):
        opts_args["infer_table_structure"] = arg_value
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.infer_table_structure is arg_value

    # -- .increment_page_number() ----------------

    def it_generates_a_PageBreak_element_when_the_page_number_is_incremented(
        self, opts_args: dict[str, Any]
    ):
        opts = PptxPartitionerOptions(**opts_args)
        # -- move to the first slide --
        list(opts.increment_page_number())

        page_break_iter = opts.increment_page_number()

        assert isinstance(next(page_break_iter, None), PageBreak)
        assert opts.page_number == 2
        with pytest.raises(StopIteration):
            next(page_break_iter)

    def but_it_does_not_generate_a_PageBreak_element_for_the_first_slide(
        self, opts_args: dict[str, Any]
    ):
        opts = PptxPartitionerOptions(**opts_args)

        page_break_iter = opts.increment_page_number()

        with pytest.raises(StopIteration):
            next(page_break_iter)
        assert opts.page_number == 1

    def and_it_does_not_generate_a_PageBreak_element_when_include_page_breaks_option_is_off(
        self, opts_args: dict[str, Any]
    ):
        opts_args["include_page_breaks"] = False
        opts = PptxPartitionerOptions(**opts_args)
        # -- move to the first slide --
        list(opts.increment_page_number())

        page_break_iter = opts.increment_page_number()

        with pytest.raises(StopIteration):
            next(page_break_iter)
        assert opts.page_number == 2

    # -- .last_modified --------------------------

    def it_gets_last_modified_from_the_filesystem_when_a_path_is_provided(
        self, opts_args: dict[str, Any], get_last_modified_date_: Mock
    ):
        opts_args["file_path"] = "a/b/spreadsheet.pptx"
        get_last_modified_date_.return_value = "2024-04-02T20:32:35"
        opts = PptxPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        get_last_modified_date_.assert_called_once_with("a/b/spreadsheet.pptx")
        assert last_modified == "2024-04-02T20:32:35"

    def and_it_falls_back_to_None_for_the_last_modified_date_when_no_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        file = io.BytesIO(b"abcdefg")
        opts_args["file"] = file
        opts = PptxPartitionerOptions(**opts_args)

        last_modified = opts.last_modified

        assert last_modified is None

    # -- .metadata_file_path ---------------------

    @pytest.mark.parametrize("file_path", ["u/v/w.pptx", None])
    def it_uses_the_filename_argument_when_provided(
        self, file_path: str | None, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = file_path
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.metadata_file_path == file_path

    # -- .page_number ----------------------------

    def it_keeps_track_of_the_page_number(self, opts_args: dict[str, Any]):
        """In PPTX, page-number is the slide number."""
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.page_number == 0
        list(opts.increment_page_number())
        assert opts.page_number == 1
        list(opts.increment_page_number())
        assert opts.page_number == 2

    def it_assigns_the_correct_page_number_when_starting_page_number_is_given(
        self, opts_args: dict[str, Any]
    ):
        opts = PptxPartitionerOptions(**opts_args, starting_page_number=3)
        # -- move to the "first" slide --
        list(opts.increment_page_number())

        table_metadata = opts.table_metadata(text_as_html="<table><tr/></table>")
        text_metadata = opts.text_metadata()

        assert isinstance(table_metadata, ElementMetadata)
        assert isinstance(text_metadata, ElementMetadata)
        assert text_metadata.page_number == 3
        assert table_metadata.page_number == 3

    # -- .pptx_file ------------------------------

    def it_uses_the_path_to_open_the_presentation_when_file_path_is_provided(
        self, opts_args: dict[str, Any]
    ):
        opts_args["file_path"] = "l/m/n.pptx"
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.pptx_file == "l/m/n.pptx"

    def and_it_uses_a_SpooledTemporaryFile_directly(self, opts_args: dict[str, Any]):
        with tempfile.SpooledTemporaryFile() as spooled_temp_file:
            spooled_temp_file.write(b"abcdefg")
            opts_args["file"] = spooled_temp_file
            opts = PptxPartitionerOptions(**opts_args)

            pptx_file = opts.pptx_file

            assert pptx_file is spooled_temp_file
            assert pptx_file.read() == b"abcdefg"

    def and_it_uses_the_provided_file_directly_when_not_a_SpooledTemporaryFile(
        self, opts_args: dict[str, Any]
    ):
        file = io.BytesIO(b"abcdefg")
        opts_args["file"] = file
        opts = PptxPartitionerOptions(**opts_args)

        pptx_file = opts.pptx_file

        assert pptx_file is file
        assert isinstance(pptx_file, io.BytesIO)
        assert pptx_file.getvalue() == b"abcdefg"

    def but_it_raises_ValueError_when_neither_a_file_path_or_file_is_provided(
        self, opts_args: dict[str, Any]
    ):
        opts = PptxPartitionerOptions(**opts_args)

        with pytest.raises(ValueError, match="No PPTX document specified, either `filename` or "):
            opts.pptx_file

    # -- .strategy -------------------------------

    @pytest.mark.parametrize("arg_value", ["fast", "hi_res"])
    def it_knows_which_partitioning_strategy_to_use(
        self, arg_value: str, opts_args: dict[str, Any]
    ):
        opts_args["strategy"] = arg_value
        opts = PptxPartitionerOptions(**opts_args)

        assert opts.strategy == arg_value

    # -- .table_metadata -------------------------

    def it_can_create_table_metadata(
        self, last_modified_prop_: Mock, metadata_file_path_prop_: Mock, opts_args: dict[str, Any]
    ):
        metadata_file_path_prop_.return_value = "d/e/f.pptx"
        last_modified_prop_.return_value = "2024-04-02T19:51:55"
        opts = PptxPartitionerOptions(**opts_args)
        # -- move to the first slide --
        list(opts.increment_page_number())

        metadata = opts.table_metadata(text_as_html="<table><tr/></table>")

        assert isinstance(metadata, ElementMetadata)
        assert metadata.filename == "f.pptx"
        assert metadata.last_modified == "2024-04-02T19:51:55"
        assert metadata.page_number == 1
        assert metadata.text_as_html == "<table><tr/></table>"

    # -- .text_metadata -------------------------

    def it_can_create_text_metadata(
        self, last_modified_prop_: Mock, metadata_file_path_prop_: Mock, opts_args: dict[str, Any]
    ):
        metadata_file_path_prop_.return_value = "d/e/f.pptx"
        last_modified_prop_.return_value = "2024-04-02T19:56:40"
        opts = PptxPartitionerOptions(**opts_args)
        # -- move to the first slide --
        list(opts.increment_page_number())

        metadata = opts.text_metadata(category_depth=2)

        assert isinstance(metadata, ElementMetadata)
        assert metadata.filename == "f.pptx"
        assert metadata.last_modified == "2024-04-02T19:56:40"
        assert metadata.page_number == 1
        assert metadata.category_depth == 2

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest):
        return function_mock(request, "unstructured.partition.pptx.get_last_modified_date")

    @pytest.fixture()
    def last_modified_prop_(self, request: FixtureRequest):
        return property_mock(request, PptxPartitionerOptions, "last_modified")

    @pytest.fixture()
    def metadata_file_path_prop_(self, request: FixtureRequest):
        return property_mock(request, PptxPartitionerOptions, "metadata_file_path")


@pytest.mark.parametrize("starting_page_number", [1, 3, 10])
@pytest.mark.parametrize("slide_count", [0, 1, 2])
@pytest.mark.parametrize("include_page_breaks", [True, False])
def test_partition_pptx_emits_breaks_only_between_slides_with_page_offset(
    starting_page_number: int, slide_count: int, include_page_breaks: bool
):
    presentation = pptx.Presentation()
    for index in range(slide_count):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        shape.text = f"Slide {index + 1}"
    file = io.BytesIO()
    presentation.save(file)
    file.seek(0)

    elements = partition_pptx(
        file=file,
        starting_page_number=starting_page_number,
        include_page_breaks=include_page_breaks,
        languages=["eng"],
    )

    breaks = [e for e in elements if isinstance(e, PageBreak)]
    expected_pages = list(range(starting_page_number, starting_page_number + slide_count - 1))
    assert [e.metadata.page_number for e in breaks] == (
        expected_pages if include_page_breaks else []
    )
    content = [e for e in elements if not isinstance(e, PageBreak)]
    assert [e.text for e in content] == [f"Slide {index + 1}" for index in range(slide_count)]
    assert [e.metadata.page_number for e in content] == list(
        range(starting_page_number, starting_page_number + slide_count)
    )
    if elements:
        assert not isinstance(elements[0], PageBreak)


@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize("with_table", [True, False], ids=["table", "soft-limit"])
def test_partition_pptx_page_breaks_preserve_chunk_text_and_slide_numbers(
    chunking_strategy: str, with_table: bool
):
    presentation = pptx.Presentation()
    for slide_number in range(1, 4):
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = f"Slide {slide_number} results"
        if not with_table:
            continue
        table = slide.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(6), Inches(1)).table
        table.cell(0, 0).text = "Region"
        table.cell(0, 1).text = "Revenue"
        table.cell(1, 0).text = "EMEA"
        table.cell(1, 1).text = str(slide_number)
    file = io.BytesIO()
    presentation.save(file)

    def partition(include_page_breaks: bool) -> list[Element]:
        # -- Either an isolated table or a title past the soft limit ends the preceding chunk. --
        return partition_pptx(
            file=io.BytesIO(file.getvalue()),
            include_page_breaks=include_page_breaks,
            chunking_strategy=chunking_strategy,
            new_after_n_chars=None if with_table else 10,
            languages=["eng"],
        )

    chunks = partition(include_page_breaks=True)
    titles = [c for c in chunks if c.text.startswith("Slide ")]
    assert [c.metadata.page_number for c in titles] == [1, 2, 3]
    for chunk in chunks:
        assert chunk.metadata.orig_elements
        first_text = next(e for e in chunk.metadata.orig_elements if e.text.strip())
        assert chunk.metadata.page_number == first_text.metadata.page_number

    without_breaks = partition(include_page_breaks=False)
    assert [(c.text, c.metadata.page_number) for c in chunks] == [
        (c.text, c.metadata.page_number) for c in without_breaks
    ]


@pytest.mark.parametrize("chunking_strategy", ["basic", "by_title"])
@pytest.mark.parametrize(
    ("slide_titles", "expected"),
    [
        pytest.param(
            ("Alpha beta gamma", None),
            [("Alpha beta gamma", 1)],
            id="trailing-blank-slide",
        ),
        pytest.param(
            ("Alpha beta gamma", None, "Delta epsilon zeta", None),
            [("Alpha beta gamma", 1), ("gamma\n\nDelta epsilon zeta", 3)],
            id="blank-slides-preserve-overlap",
        ),
    ],
)
def test_partition_pptx_blank_slides_do_not_emit_overlap_only_chunks(
    chunking_strategy: str,
    slide_titles: tuple[str | None, ...],
    expected: list[tuple[str, int]],
):
    presentation = pptx.Presentation()
    for title in slide_titles:
        if title is None:
            presentation.slides.add_slide(presentation.slide_layouts[6])
            continue
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = title
    file = io.BytesIO()
    presentation.save(file)

    def partition(include_page_breaks: bool) -> list[Element]:
        return partition_pptx(
            file=io.BytesIO(file.getvalue()),
            include_page_breaks=include_page_breaks,
            chunking_strategy=chunking_strategy,
            new_after_n_chars=10,
            overlap=5,
            overlap_all=True,
            languages=["eng"],
        )

    chunks = partition(include_page_breaks=True)
    assert [(c.text, c.metadata.page_number) for c in chunks] == expected
    without_breaks = partition(include_page_breaks=False)
    assert [(c.text, c.metadata.page_number) for c in chunks] == [
        (c.text, c.metadata.page_number) for c in without_breaks
    ]


@pytest.mark.parametrize("input_kind", ["filename", "file"])
def test_partition_pptx_preserves_email_slide_and_depth_metadata(tmp_path, input_kind):
    presentation = pptx.Presentation()
    for slide_number in range(2):
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        title_frame = slide.shapes.title.text_frame
        title_frame.text = "First heading"
        title_frame.add_paragraph().text = f"title{slide_number}@example.com"
        title_frame.add_paragraph().text = "Next heading"
        body_frame = slide.placeholders[1].text_frame
        body_frame.text = f"body{slide_number}@example.com"
        body_frame.paragraphs[0].level = 2

    filename = tmp_path / "emails.pptx"
    presentation.save(filename)
    kwargs = (
        {"filename": str(filename)}
        if input_kind == "filename"
        else {
            "file": io.BytesIO(filename.read_bytes()),
            "metadata_filename": filename.name,
        }
    )
    elements = partition_pptx(
        **kwargs,
        starting_page_number=10,
        include_page_breaks=False,
        metadata_last_modified="2024-04-02T20:32:35",
        languages=["eng"],
    )

    emails = [element for element in elements if isinstance(element, EmailAddress)]
    assert [(e.text, e.metadata.page_number, e.metadata.category_depth) for e in emails] == [
        ("title0@example.com", 10, 1),
        ("body0@example.com", 10, 2),
        ("title1@example.com", 11, 1),
        ("body1@example.com", 11, 2),
    ]
    assert all(e.metadata.filename == filename.name for e in emails)
    assert all(e.metadata.last_modified == "2024-04-02T20:32:35" for e in emails)
    titles = [element for element in elements if isinstance(element, Title)]
    assert [(e.text, e.metadata.category_depth) for e in titles] == [
        ("First heading", 0),
        ("Next heading", 1),
        ("First heading", 0),
        ("Next heading", 1),
    ]


@pytest.mark.parametrize(("width", "height"), [(8, 16), (24, 2)])
def test_oversized_tables_with_visible_headers_are_retained(width, height):
    presentation = pptx.Presentation()
    presentation.slide_width = Inches(10)
    presentation.slide_height = Inches(7.5)
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(1, 1, Inches(1), Inches(0.5), Inches(width), Inches(height))
    table.table.cell(0, 0).text = "Visible header"
    stream = io.BytesIO()
    presentation.save(stream)
    stream.seek(0)
    assert partition_pptx(file=stream, languages=["eng"])[0].text == "Visible header"


@pytest.mark.parametrize(
    "transform", [{"flip_h": True}, {"rotation": 180}, {"child_extent": (0, 0)}]
)
def test_keeps_table_in_group_with_unmapped_coordinates(tmp_path, transform):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(1, 1, Inches(30), Inches(30), Inches(2), Inches(1))
    table.table.cell(0, 0).text = "Visible"
    _add_group(
        slide.shapes._spTree,
        [table._element],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(30), Inches(30)),
        shape_id=100,
        **{"child_extent": (Inches(2), Inches(1)), **transform},
    )
    path = str(tmp_path / "group.pptx")
    presentation.save(path)
    assert [e.text for e in partition_pptx(filename=path)] == ["Visible"]


def test_rotated_picture_in_nonuniform_group_is_not_culled(tmp_path, monkeypatch):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    image = io.BytesIO()
    PILImage.new("RGB", (2, 2)).save(image, format="PNG")
    picture = slide.shapes.add_picture(image, Inches(30), Inches(30), Inches(2), Inches(2))
    picture.rotation = 45
    _add_group(
        slide.shapes._spTree,
        [picture._element],
        offset=(Inches(1), Inches(1)),
        extent=(Inches(2), Inches(1)),
        child_offset=(Inches(30), Inches(30)),
        child_extent=(Inches(2), Inches(2)),
        shape_id=100,
    )

    class PictureReader:
        @classmethod
        def iter_elements(cls, picture, opts):
            yield Image("Kept", metadata=opts.text_metadata())

    monkeypatch.setattr(PptxPartitionerOptions, "_PicturePartitionerCls", PictureReader)
    path = str(tmp_path / "rotated.pptx")
    presentation.save(path)
    assert [e.text for e in partition_pptx(filename=path)] == ["Kept"]


@pytest.mark.parametrize("width", ["1828800.0", ""])
def test_unreadable_table_width_keeps_table_and_following_text(width):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    table = slide.shapes.add_table(1, 1, Inches(1), Inches(1), Inches(2), Inches(1))
    table.table.cell(0, 0).text = "Table content"
    table._element.xfrm.ext.set("cx", width)
    slide.shapes.add_textbox(Inches(1), Inches(3), Inches(3), Inches(1)).text = "After"

    elements = partition_pptx(file=_saved(prs), languages=["eng"])
    assert [e.text for e in elements] == ["Table content", "After"]


@pytest.mark.usefixtures("fake_picture_partitioner")
@pytest.mark.parametrize("kind", ["table", "picture"])
@pytest.mark.parametrize(
    ("width", "height", "grouped"),
    [("9" * 400, "914400", True), ("-1", "-1", True), ("-1", "-1", False)],
)
def test_invalid_extent_keeps_shape_and_following_text(kind, width, height, grouped):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    if kind == "table":
        shape = slide.shapes.add_table(1, 1, Inches(1), Inches(1), Inches(2), Inches(1))
        shape.table.cell(0, 0).text = "Table content"
        expected = "Table content"
    else:
        image = io.BytesIO()
        PILImage.new("RGB", (2, 2)).save(image, format="PNG")
        shape = slide.shapes.add_picture(image, Inches(1), Inches(1), Inches(2), Inches(1))
        expected = "fallback picture"
    shape._element.xfrm.ext.set("cx", width)
    shape._element.xfrm.ext.set("cy", height)
    if grouped:
        _add_group(
            slide.shapes._spTree,
            [shape._element],
            offset=(0, 0),
            extent=(Inches(4), Inches(4)),
            child_offset=(0, 0),
            child_extent=(Inches(2), Inches(2)),
            shape_id=100,
        )
    slide.shapes.add_textbox(Inches(1), Inches(4), Inches(3), Inches(1)).text = "After"

    assert [e.text for e in partition_pptx(file=_saved(prs))] == [expected, "After"]
