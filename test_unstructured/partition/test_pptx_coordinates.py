import io

import pptx
import pytest
from pptx.util import Inches

from unstructured.documents.coordinates import PointSpace
from unstructured.partition.pptx import partition_pptx


@pytest.mark.parametrize("kind", ["textbox", "title", "table", "group"])
def test_shape_coordinates_are_available_in_point_space(kind):
    presentation = pptx.Presentation()
    presentation.slide_width = Inches(10)
    presentation.slide_height = Inches(7.5)
    slide = presentation.slides.add_slide(presentation.slide_layouts[0 if kind == "title" else 6])
    if kind == "table":
        shape = slide.shapes.add_table(1, 1, Inches(1), Inches(2), Inches(3), Inches(1))
        shape.table.cell(0, 0).text = "Located content"
    elif kind == "title":
        shape = slide.shapes.title
        shape.left, shape.top, shape.width, shape.height = map(Inches, (1, 2, 3, 1))
        shape.text = "Located content"
    else:
        group = slide.shapes.add_group_shape() if kind == "group" else None
        shapes = group.shapes if group is not None else slide.shapes
        shape = shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
        shape.text = "Located content"
        if group is not None:
            group.left, group.top, group.width, group.height = map(Inches, (2, 1, 6, 2))
    file = io.BytesIO()
    presentation.save(file)

    element = partition_pptx(file=file, include_coordinates=True, languages=["eng"])[0]

    assert element.metadata.coordinates is not None
    assert element.metadata.coordinates.system == PointSpace(width=720, height=540)
    expected = (
        ((144, 468), (144, 324), (576, 324), (576, 468))
        if kind == "group"
        else ((72, 396), (72, 324), (288, 324), (288, 396))
    )
    assert element.metadata.coordinates.points == expected


def test_rotated_shape_uses_its_enclosing_rectangle():
    presentation = pptx.Presentation()
    presentation.slide_width, presentation.slide_height = Inches(10), Inches(7.5)
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    shape = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    shape.text = "Rotated content"
    shape.rotation = 90
    file = io.BytesIO()
    presentation.save(file)

    element = partition_pptx(file=file, include_coordinates=True, languages=["eng"])[0]

    assert element.metadata.coordinates.points == ((144, 468), (144, 252), (216, 252), (216, 468))


def test_coordinate_extraction_is_opt_in():
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text = "Content"
    file = io.BytesIO()
    presentation.save(file)

    assert partition_pptx(file=file, languages=["eng"])[0].metadata.coordinates is None


@pytest.mark.parametrize(("height", "rotation"), [(1, 45), (1, 90), (1, 270), (2, 45)])
def test_group_scales_the_child_before_rotation(height, rotation):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    group = slide.shapes.add_group_shape()
    child = group.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    child.text = "Rotated child"
    child.rotation = rotation
    group.width, group.height = Inches(4), Inches(height)
    stream = io.BytesIO()
    presentation.save(stream)

    element = partition_pptx(file=stream, include_coordinates=True, languages=["eng"])[0]

    if height == 1:
        assert element.metadata.coordinates is None
        return
    points = element.metadata.coordinates.points
    side = 72 * (4 + height) / 2**0.5
    for values in zip(*points):
        assert max(values) - min(values) == pytest.approx(side)


@pytest.mark.parametrize(
    ("attribute", "value"), [("rot", "5400000"), ("flipH", "1"), ("flipV", "1")]
)
@pytest.mark.parametrize("nested", [True, False])
def test_unsupported_group_transforms_omit_coordinates(attribute, value, nested):
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    outer = slide.shapes.add_group_shape()
    group = outer.shapes.add_group_shape() if nested else outer
    child = group.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    child.text = "Grouped text"
    outer._element.grpSpPr.xfrm.set(attribute, value)
    stream = io.BytesIO()
    presentation.save(stream)

    element = partition_pptx(file=stream, include_coordinates=True, languages=["eng"])[0]

    assert element.text == "Grouped text"
    assert element.metadata.coordinates is None


def test_title_inherits_rotation_from_layout():
    presentation = pptx.Presentation()
    presentation.slide_width, presentation.slide_height = Inches(10), Inches(7.5)
    layout = presentation.slide_layouts[0]
    title = layout.placeholders[0]
    title.left, title.top = Inches(1), Inches(3)
    title.width, title.height = Inches(6), Inches(1)
    title.rotation = 270
    slide = presentation.slides.add_slide(layout)
    slide.shapes.title.text = "Inherited position"
    file = io.BytesIO()
    presentation.save(file)

    elements = partition_pptx(file=file, include_coordinates=True, languages=["eng"])
    element = next(e for e in elements if e.text == "Inherited position")
    points = element.metadata.coordinates.points
    expected = ((252, 504), (252, 72), (324, 72), (324, 504))
    assert len(points) == len(expected)
    for actual, target in zip(points, expected):
        assert actual == pytest.approx(target)


@pytest.mark.parametrize("attribute", ["cx", "cy"])
def test_malformed_table_extent_does_not_drop_following_shapes(attribute):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    table = slide.shapes.add_table(1, 1, Inches(1), Inches(1), Inches(2), Inches(1))
    table.table.cell(0, 0).text = "Table content"
    table._element.xfrm.ext.set(attribute, "invalid")
    slide.shapes.add_textbox(Inches(1), Inches(3), Inches(3), Inches(1)).text = "After"
    stream = io.BytesIO()
    prs.save(stream)

    elements = partition_pptx(file=stream, include_coordinates=True, languages=["eng"])
    assert [e.text for e in elements] == ["Table content", "After"]
    assert elements[0].metadata.coordinates is None
    assert elements[1].metadata.coordinates is not None
