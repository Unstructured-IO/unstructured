from __future__ import annotations

import asyncio
import inspect
import json
import os
import tempfile
import warnings

import pytest

from unstructured import utils
from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import ElementMetadata, NarrativeText, Table, Title


@pytest.fixture()
def input_data():
    return [
        {"text": "This is a sentence."},
        {"text": "This is another sentence.", "meta": {"score": 0.1}},
    ]


@pytest.fixture()
def output_jsonl_file(tmp_path):
    return os.path.join(tmp_path, "output.jsonl")


@pytest.fixture()
def input_jsonl_file(tmp_path, input_data):
    file_path = os.path.join(tmp_path, "input.jsonl")
    with open(file_path, "w+") as input_file:
        input_file.writelines([json.dumps(obj) + "\n" for obj in input_data])
    return file_path


def test_save_as_jsonl(input_data, output_jsonl_file):
    utils.save_as_jsonl(input_data, output_jsonl_file)
    with open(output_jsonl_file) as output_file:
        file_data = [json.loads(line) for line in output_file]
    assert file_data == input_data


def test_read_as_jsonl(input_jsonl_file, input_data):
    file_data = utils.read_from_jsonl(input_jsonl_file)
    assert file_data == input_data


def test_requires_dependencies_decorator():
    @utils.requires_dependencies(dependencies="numpy")
    def test_func():
        import numpy  # noqa: F401

    test_func()


def test_requires_dependencies_decorator_multiple():
    @utils.requires_dependencies(dependencies=["numpy", "pandas"])
    def test_func():
        import numpy  # noqa: F401
        import pandas  # noqa: F401

    test_func()


def test_requires_dependencies_decorator_import_error():
    @utils.requires_dependencies(dependencies="not_a_package")
    def test_func():
        import not_a_package  # noqa: F401

    with pytest.raises(ImportError):
        test_func()


def test_requires_dependencies_decorator_import_error_multiple():
    @utils.requires_dependencies(dependencies=["not_a_package", "numpy"])
    def test_func():
        import not_a_package  # noqa: F401
        import numpy  # noqa: F401

    with pytest.raises(ImportError):
        test_func()


def test_requires_dependencies_decorator_async():
    @utils.requires_dependencies(dependencies="numpy")
    async def test_func():
        import numpy  # noqa: F401

        return "done"

    assert inspect.iscoroutinefunction(test_func)
    assert asyncio.run(test_func()) == "done"


def test_requires_dependencies_decorator_async_import_error():
    @utils.requires_dependencies(dependencies="not_a_package")
    async def test_func():
        import not_a_package  # noqa: F401

    with pytest.raises(ImportError):
        asyncio.run(test_func())


def test_requires_dependencies_decorator_emits_no_deprecation_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)

        @utils.requires_dependencies(dependencies="numpy")
        async def test_func():
            pass

    assert inspect.iscoroutinefunction(test_func)


def test_requires_dependencies_decorator_keeps_legacy_marked_callables_async():
    async def implementation():
        return "done"

    def handler():
        return implementation()

    handler._is_coroutine = asyncio.coroutines._is_coroutine  # pyright: ignore

    decorated = utils.requires_dependencies(dependencies="json")(handler)

    assert inspect.iscoroutinefunction(decorated)
    assert asyncio.run(decorated()) == "done"


def test_requires_dependencies_decorator_in_class():
    @utils.requires_dependencies(dependencies="numpy")
    class TestClass:
        def __init__(self):
            import numpy  # noqa: F401

    TestClass()


@pytest.mark.parametrize("iterator", [[0, 1], (0, 1), range(10), [0], (0,), range(1)])
def test_first_gives_first(iterator):
    assert utils.first(iterator) == 0


@pytest.mark.parametrize("iterator", [[], ()])
def test_first_raises_if_empty(iterator):
    with pytest.raises(ValueError):
        utils.first(iterator)


@pytest.mark.parametrize("iterator", [[0], (0,), range(1)])
def test_only_gives_only(iterator):
    assert utils.only(iterator) == 0


@pytest.mark.parametrize("iterator", [[0, 1], (0, 1), range(10)])
def test_only_raises_when_len_more_than_1(iterator):
    with pytest.raises(ValueError):
        utils.only(iterator)


@pytest.mark.parametrize("iterator", [[], ()])
def test_only_raises_if_empty(iterator):
    with pytest.raises(ValueError):
        utils.only(iterator)


def test_a_box_nested_with_no_tolerance_is_inside_its_parent():
    parent = (0, 0, 100, 100)
    child = (10, 10, 20, 20)
    assert utils.is_parent_box(parent, child) is True
    assert utils.is_parent_box(parent, child, add=0) is True
    assert utils.is_parent_box(parent, (15, 15)) is True
    assert utils.is_parent_box(parent, (200, 200, 210, 210)) is False
    assert utils.is_parent_box(parent, (-1, -1, 10, 10)) is False
    assert utils.is_parent_box(parent, (-1, -1, 10, 10), add=1) is True


@pytest.mark.parametrize(
    ("coords1", "coords2", "text1", "text2", "nested_error_tolerance_px", "expectation"),
    [
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "Some lovely title",
            "Some lovely text",
            5,  # large nested_error_tolerance_px
            {
                "overlapping_elements": ["Title(ix=0)", "NarrativeText(ix=1)"],
                "parent_element": "Title(ix=0)",
                "overlapping_case": "nested NarrativeText in Title",
                "overlap_percentage": "100%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "Some lovely title",
            "Some lovely text",
            1,  # small nested_error_tolerance_px
            {
                "overlapping_elements": ["0. Title(ix=0)", "1. NarrativeText(ix=1)"],
                "parent_element": None,
                "overlapping_case": "partial overlap sharing 50.0% of the text from1. "
                "NarrativeText(2-gram)",
                "overlap_percentage": "11.11%",
                "metadata": {
                    "largest_ngram_percentage": 50.0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "Some lovely title",
            "Some lovely title",  # same title
            1,
            {
                "overlapping_elements": ["0. Title(ix=0)", "1. NarrativeText(ix=1)"],
                "parent_element": None,
                "overlapping_case": "partial overlap with duplicate text",
                "overlap_percentage": "11.11%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "Some lovely title",
            "",  # empty title
            1,
            {
                "overlapping_elements": ["1. NarrativeText(ix=1)", "0. Title(ix=0)"],
                "parent_element": None,
                "overlapping_case": ("partial overlap with empty content in 1. NarrativeText"),
                "overlap_percentage": "11.11%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "",  # empty 1st title
            "Some lovely title",
            1,
            {
                "overlapping_elements": ["0. Title(ix=0)", "1. NarrativeText(ix=1)"],
                "parent_element": None,
                "overlapping_case": "partial overlap with empty content in 0. Title",
                "overlap_percentage": "11.11%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((4, 5), (4, 8), (7, 8), (7, 5)),
            ((2, 3), (2, 6), (5, 6), (5, 3)),
            "Some lovely title",
            "Something totally different here",  # diff text
            1,
            {
                "overlapping_elements": ["0. Title(ix=0)", "1. NarrativeText(ix=1)"],
                "parent_element": None,
                "overlapping_case": "partial overlap without sharing text",
                "overlap_percentage": "11.11%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "5.88%",
                    "max_area": "9pxˆ2",
                    "min_area": "9pxˆ2",
                    "total_area": "18pxˆ2",
                },
            },
        ),
        (
            ((5, 6), (5, 10), (8, 10), (8, 6)),  # diff coordinates
            ((1, 3), (2, 7), (6, 7), (5, 3)),
            "Some lovely title",
            "Some lovely text",
            1,
            {
                "overlapping_elements": ["0. Title(ix=0)", "1. NarrativeText(ix=1)"],
                "parent_element": None,
                "overlapping_case": "Small partial overlap",
                "overlap_percentage": "8.33%",
                "metadata": {
                    "largest_ngram_percentage": 0,
                    "overlap_percentage_total": "3.23%",
                    "max_area": "20pxˆ2",
                    "min_area": "12pxˆ2",
                    "total_area": "32pxˆ2",
                },
            },
        ),
    ],
)
def test_catch_overlapping_and_nested_bboxes(
    coords1, coords2, text1, text2, nested_error_tolerance_px, expectation
):
    elements = [
        Title(
            text=text1,
            coordinates=coords1,
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
        NarrativeText(
            text=text2,
            coordinates=coords2,
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
    ]
    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(
        elements,
        nested_error_tolerance_px,
        sm_overlap_threshold=10.0,
    )
    assert overlapping_flag is True
    assert overlapping_cases[0] == expectation


def test_catch_overlapping_and_nested_bboxes_non_overlapping_case():
    elements = [
        Title(
            text="Some lovely title",
            coordinates=((4, 6), (4, 7), (7, 7), (7, 6)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
        NarrativeText(
            text="Some lovely text",
            coordinates=((6, 8), (6, 9), (9, 9), (9, 8)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
    ]
    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(
        elements,
        1,
        sm_overlap_threshold=10.0,
    )
    assert overlapping_flag is False
    assert overlapping_cases == []


@pytest.mark.parametrize("n_filler", [0, 100, 1000])
def test_catch_overlapping_and_nested_bboxes_keeps_category_past_element_99(n_filler):
    coordinate_system = PixelSpace(width=1000, height=1000)
    fillers = [
        NarrativeText(
            text=f"filler {i}",
            coordinates=((0, i), (0, i + 1), (5, i + 1), (5, i)),
            coordinate_system=coordinate_system,
            metadata=ElementMetadata(page_number=1),
        )
        for i in range(n_filler)
    ]
    elements = fillers + [
        Table(
            text="cell a cell b",
            coordinates=((0, 0), (0, 500), (500, 500), (500, 0)),
            coordinate_system=coordinate_system,
            metadata=ElementMetadata(page_number=2),
        ),
        Title(
            text="cell a",
            coordinates=((10, 10), (10, 50), (100, 50), (100, 10)),
            coordinate_system=coordinate_system,
            metadata=ElementMetadata(page_number=2),
        ),
    ]

    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(elements)

    assert overlapping_flag is True
    assert overlapping_cases[0]["overlapping_elements"] == [
        f"Table(ix={n_filler})",
        f"Title(ix={n_filler + 1})",
    ]
    assert overlapping_cases[0]["overlapping_case"] == "nested Title in Table"


def test_catch_overlapping_and_nested_bboxes_returns_no_cases_for_no_elements():
    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes([])

    assert overlapping_flag is False
    assert overlapping_cases == []


def test_catch_overlapping_and_nested_bboxes_compares_elements_that_have_no_page_number():
    # -- elements from a partitioner that assigns no page-number are all on page 1 --
    elements = [
        Title(
            text="a nested title",
            coordinates=((4, 6), (4, 7), (7, 7), (7, 6)),
            coordinate_system=PixelSpace(width=20, height=20),
        ),
        NarrativeText(
            text="text in the same box",
            coordinates=((4, 6), (4, 7), (7, 7), (7, 6)),
            coordinate_system=PixelSpace(width=20, height=20),
        ),
    ]

    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(elements)

    assert overlapping_flag is True
    assert overlapping_cases[0]["overlapping_case"] == "nested NarrativeText in Title"


def test_catch_overlapping_and_nested_bboxes_handles_pages_that_are_not_in_ascending_order():
    elements = [
        Title(
            text="title on the second page",
            coordinates=((4, 6), (4, 7), (7, 7), (7, 6)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=2),
        ),
        NarrativeText(
            text="text on the first page",
            coordinates=((4, 6), (4, 7), (7, 7), (7, 6)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
    ]

    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(elements)

    assert overlapping_flag is False
    assert overlapping_cases == []


def test_catch_overlapping_and_nested_bboxes_skips_elements_without_coordinates():
    elements = [
        NarrativeText(
            text="no coordinates on page 1",
            metadata=ElementMetadata(page_number=1),
        ),
        Title(
            text="outer title",
            coordinates=((0, 0), (0, 10), (10, 10), (10, 0)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
        Table(
            text="inner table",
            coordinates=((2, 2), (2, 8), (8, 8), (8, 2)),
            coordinate_system=PixelSpace(width=20, height=20),
            metadata=ElementMetadata(page_number=1),
        ),
    ]

    overlapping_flag, overlapping_cases = utils.catch_overlapping_and_nested_bboxes(elements)

    assert overlapping_flag is True
    assert overlapping_cases[0]["overlapping_elements"] == [
        "Title(ix=1)",
        "Table(ix=2)",
    ]
    assert overlapping_cases[0]["parent_element"] == "Title(ix=1)"
    assert overlapping_cases[0]["overlapping_case"] == "nested Table in Title"


def test_only_returns_singleton_iterable():
    singleton_iterable = [42]
    result = utils.only(singleton_iterable)
    assert result == 42


def test_only_raises_on_non_singleton_iterable():
    singleton_iterable = [42, 0]
    with pytest.raises(ValueError):
        utils.only(singleton_iterable)


def test_calculate_shared_ngram_percentage_returns_null_vals_for_empty_str():
    str1 = ""
    str2 = "banana orange pineapple"
    n = 2
    percent, common_ngrams = utils.calculate_shared_ngram_percentage(str1, str2, n)
    assert percent == 0
    assert not bool(common_ngrams)


@pytest.mark.parametrize(
    ("first_string", "second_string", "expected"),
    [
        ("red green blue", "red green blue", (100.0, {("red", "green"), ("green", "blue")}, "2")),
        ("red red red", "red red red", (50.0, {("red", "red")}, "2")),
        ("a b c d e", "x b c d z", (33.33, {("b", "c", "d")}, "3")),
        ("a b c X d e f", "a b c Y d e f", (40.0, {("a", "b", "c"), ("d", "e", "f")}, "3")),
        ("a b c d e", "b c d", (100.0, {("b", "c"), ("c", "d")}, "2")),
        ("b d", "a b c d e", (100.0, {("b",), ("d",)}, "1")),
        ("one two", " ", (0, set(), "0")),
        ("alpha", "alpha", (0, set(), "1")),
        ("one two", "三 四", (0, set(), "1")),
        ("α\tβ γ δ", "x β γ y", (33.33, {("β", "γ")}, "2")),
    ],
)
def test_calculate_largest_ngram_percentage_preserves_shared_grams_and_reference_length(
    first_string, second_string, expected
):
    assert utils.calculate_largest_ngram_percentage(first_string, second_string) == expected


@pytest.mark.parametrize("common_length", [1, 2, 3, 7, 8, 9, 15, 16, 30, 31])
def test_calculate_largest_ngram_percentage_finds_the_longest_shared_run(common_length):
    common = [f"shared{i}" for i in range(common_length)]
    first = common + [f"left{i}" for i in range(32 - common_length)]
    second = [f"right{i}" for i in range(32 - common_length)] + common

    assert utils.calculate_largest_ngram_percentage(" ".join(first), " ".join(second)) == (
        round(100 / (32 - common_length + 1), 2),
        {tuple(common)},
        str(common_length),
    )


class DescribeGroupElementsByParentId:
    """Unit tests for group_elements_by_parent_id function."""

    def it_groups_elements_by_parent_id_with_orphans_in_none_group(self):
        e1 = Title("Title 1")
        e1.metadata.parent_id = "parent_A"
        e2 = NarrativeText("Child of A")
        e2.metadata.parent_id = "parent_A"
        e3 = NarrativeText("Orphan 1")  # parent_id = None
        e4 = Title("Title 2")
        e4.metadata.parent_id = "parent_B"
        e5 = NarrativeText("Orphan 2")  # parent_id = None

        elements = [e1, e2, e3, e4, e5]
        result = utils.group_elements_by_parent_id(elements)

        assert list(result.keys()) == ["parent_A", None, "parent_B"]
        assert [e.text for e in result["parent_A"]] == ["Title 1", "Child of A"]
        assert [e.text for e in result[None]] == ["Orphan 1", "Orphan 2"]
        assert [e.text for e in result["parent_B"]] == ["Title 2"]

    def it_assigns_orphans_to_previous_element_group_when_assign_orphans_is_true(self):
        e1 = Title("Title 1")
        e1.metadata.parent_id = "parent_A"
        e2 = NarrativeText("Child of A")
        e2.metadata.parent_id = "parent_A"
        e3 = NarrativeText("Orphan 1")  # parent_id = None
        e4 = Title("Title 2")
        e4.metadata.parent_id = "parent_B"
        e5 = NarrativeText("Orphan 2")  # parent_id = None

        elements = [e1, e2, e3, e4, e5]
        result = utils.group_elements_by_parent_id(elements, assign_orphans=True)

        assert list(result.keys()) == ["parent_A", "parent_B"]
        assert [e.text for e in result["parent_A"]] == ["Title 1", "Child of A", "Orphan 1"]
        assert [e.text for e in result["parent_B"]] == ["Title 2", "Orphan 2"]

    def it_keeps_first_orphan_in_none_group_when_assign_orphans_is_true(self):
        e1 = NarrativeText("First orphan")  # parent_id = None
        e2 = Title("Title 1")
        e2.metadata.parent_id = "parent_A"
        e3 = NarrativeText("Orphan 2")  # parent_id = None

        elements = [e1, e2, e3]
        result = utils.group_elements_by_parent_id(elements, assign_orphans=True)

        assert list(result.keys()) == [None, "parent_A"]
        assert [e.text for e in result[None]] == ["First orphan"]
        assert [e.text for e in result["parent_A"]] == ["Title 1", "Orphan 2"]


def _stub_temp_dir(monkeypatch: pytest.MonkeyPatch, tmp_path) -> str:
    """Point the process temp dir at ``tmp_path`` and return it as a string."""
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    return str(temp_dir)


def test_is_temp_file_path_detects_a_file_inside_the_temp_dir(monkeypatch, tmp_path):
    temp_dir = _stub_temp_dir(monkeypatch, tmp_path)
    file_path = os.path.join(temp_dir, "page.csv")

    assert utils.is_temp_file_path(file_path) is True


def test_is_temp_file_path_is_not_a_name_prefix_test(monkeypatch, tmp_path):
    """A sibling directory that merely starts with the temp-dir name is not temporary."""
    temp_dir = _stub_temp_dir(monkeypatch, tmp_path)
    sibling = temp_dir + "-exports"
    os.mkdir(sibling)
    file_path = os.path.join(sibling, "page.csv")

    assert utils.is_temp_file_path(file_path) is False


@pytest.mark.parametrize("temp_dir", ["cache", "{cwd}/work/../cache"])
def test_is_temp_file_path_detects_a_new_temp_file_when_the_temp_dir_is_not_normalized(
    monkeypatch, tmp_path, temp_dir
):
    """`GLOBAL_WORKING_DIR` can be relative or contain "..", but temp files have absolute paths."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", temp_dir.format(cwd=tmp_path))

    with tempfile.NamedTemporaryFile() as file:
        assert utils.is_temp_file_path(file.name) is True
    assert utils.is_temp_file_path(str(tmp_path / "page.csv")) is False


def test_is_temp_file_path_does_not_raise_when_the_working_directory_is_gone(monkeypatch):
    """A relative temp dir has no absolute form then, but a document elsewhere is still readable."""

    def getcwd():
        raise FileNotFoundError("the working directory was deleted")

    monkeypatch.setattr(tempfile, "tempdir", "cache")
    monkeypatch.setattr(os, "getcwd", getcwd)

    assert utils.is_temp_file_path("/data/page.csv") is False
