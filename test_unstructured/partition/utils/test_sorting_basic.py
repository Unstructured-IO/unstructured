from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import Text
from unstructured.partition.utils.constants import SORT_MODE_BASIC
from unstructured.partition.utils.sorting import coordinates_to_bbox, sort_page_elements


def test_basic_sorting_in_base_install():
    system = PixelSpace(width=100, height=100)
    top = Text(
        "top", coordinates=((10, 10), (10, 20), (30, 20), (30, 10)), coordinate_system=system
    )
    bottom = Text(
        "bottom", coordinates=((10, 40), (10, 50), (30, 50), (30, 40)), coordinate_system=system
    )

    assert coordinates_to_bbox(top.metadata.coordinates) == (10, 10, 30, 20)
    assert sort_page_elements([bottom, top], sort_mode=SORT_MODE_BASIC) == [top, bottom]
