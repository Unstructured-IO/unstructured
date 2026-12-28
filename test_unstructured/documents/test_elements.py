# pyright: reportPrivateUsage=false

"""Test-suite for `unstructured.documents.elements` module."""

from __future__ import annotations

import copy
import io
import json
import pathlib
from functools import partial
from unittest.mock import patch

import pytest

from test_unstructured.unit_utils import (
    assert_round_trips_through_JSON,
    assign_hash_ids,
    example_doc_path,
    skip_if_parser_drops_control_characters,
)
from unstructured.cleaners.core import clean_bullets, clean_prefix
from unstructured.documents.coordinates import (
    CoordinateSystem,
    Orientation,
    RelativeCoordinateSystem,
)
from unstructured.documents.elements import (
    CheckBox,
    ConsolidationStrategy,
    CoordinatesMetadata,
    DataSourceMetadata,
    Element,
    ElementMetadata,
    Image,
    Points,
    Table,
    Text,
    Title,
    assign_and_map_hash_ids,
)
from unstructured.partition.json import partition_json
from unstructured.staging.base import elements_from_base64_gzipped_json, elements_from_dicts


@pytest.mark.parametrize("element", [Element(), Text(text=""), CheckBox()])
def test_Element_autoassigns_a_UUID_then_becomes_an_idempotent_and_deterministic_hash(
    element: Element,
):
    # -- element self-assigns itself a UUID --
    assert isinstance(element.id, str)
    assert len(element.id) == 36
    assert element.id.count("-") == 4

    expected_hash = "5336294a19f32ff03ef80066fbc3e0f7"
    # -- calling `.id_to_hash()` changes the element's id-type to hash --
    assert element.id_to_hash(0) == expected_hash
    assert element.id == expected_hash

    # -- `.id_to_hash()` is idempotent --
    assert element.id_to_hash(0) == expected_hash
    assert element.id == expected_hash


def test_Text_is_JSON_serializable():
    # -- This shold run without an error --
    json.dumps(Text(text="hello there!", element_id=None).to_dict())


def test_Image_text_none_str_returns_empty_string():
    # https://github.com/Unstructured-IO/unstructured/issues/4084
    # -- `Image` elements whose `text` was normalized to `None` should still
    # -- render as a string when `__str__` is called.
    image = Image(text=None)
    assert image.text == ""
    assert str(image) == ""


@pytest.mark.parametrize("element_cls", [Text, Image])
@pytest.mark.parametrize("text", [None, "", "hello", " \u2603 ", "None"])
def test_Text_normalizes_only_none(element_cls, text):
    element = element_cls(text=text)
    expected = "" if text is None else text
    assert element.text == expected
    assert str(element) == expected
    assert element.to_dict()["text"] == expected


def test_Image_str_handles_later_none_assignment_without_mutation():
    image = Image(text="hello")
    image.text = None
    assert str(image) == ""
    assert image.text is None


@pytest.mark.parametrize(
    "element",
    [
        Element(),
        Text(text=""),  # -- element_id should be implicitly None --
        Text(text="", element_id=None),  # -- setting explicitly to None --
        CheckBox(),
    ],
)
def test_Element_self_assigns_itself_a_UUID_id(element: Element):
    assert isinstance(element.id, str)
    assert len(element.id) == 36
    assert element.id.count("-") == 4


def test_text_element_apply_cleaners():
    text_element = Text(text="[1] A Textbook on Crocodile Habitats")

    text_element.apply(partial(clean_prefix, pattern=r"\[\d{1,2}\]"))
    assert str(text_element) == "A Textbook on Crocodile Habitats"


def test_text_element_apply_multiple_cleaners():
    cleaners = [partial(clean_prefix, pattern=r"\[\d{1,2}\]"), partial(clean_bullets)]
    text_element = Text(text="[1] \u2022 A Textbook on Crocodile Habitats")
    text_element.apply(*cleaners)
    assert str(text_element) == "A Textbook on Crocodile Habitats"


def test_non_text_elements_are_serializable_to_text():
    element = CheckBox()
    assert hasattr(element, "text")
    assert element.text is not None
    assert element.text == ""
    assert str(element) == ""


@pytest.mark.parametrize("control_type", ["checkbox", "radio"])
@pytest.mark.parametrize("checked", [False, True])
def test_CheckBox_control_type_round_trips_without_changing_legacy_fields(control_type, checked):
    control = CheckBox(element_id="answer", checked=checked, control_type=control_type)
    expected = {
        "type": "CheckBox",
        "element_id": "answer",
        "text": "",
        "metadata": {},
        "checked": checked,
    }
    if control_type == "radio":
        expected["control_type"] = "radio"

    serialized = control.to_dict()
    assert serialized == expected
    restored = elements_from_dicts(json.loads(json.dumps([serialized])))[0]
    assert restored == control
    assert restored.control_type == control_type
    assert restored.to_dict() == expected


@pytest.mark.parametrize("checked", [False, True])
def test_CheckBox_legacy_dict_defaults_to_checkbox(checked):
    legacy = {
        "type": "CheckBox",
        "element_id": "answer",
        "text": "",
        "metadata": {},
        "checked": checked,
    }

    restored = elements_from_dicts([legacy])[0]

    assert restored.control_type == "checkbox"
    assert restored == CheckBox(checked=checked)
    assert restored.to_dict() == legacy


@pytest.mark.parametrize("checked", [False, True])
def test_CheckBox_equality_distinguishes_radio_buttons(checked):
    checkbox = CheckBox(checked=checked)
    radio = CheckBox(checked=checked, control_type="radio")

    assert checkbox != radio
    assert radio != checkbox
    assert checkbox == CheckBox(checked=checked, control_type="checkbox")
    assert radio == CheckBox(checked=checked, control_type="radio")


def test_CheckBox_nullable_column_restores_legacy_checkbox():
    row = {"type": "CheckBox", "checked": True, "control_type": None}
    restored = elements_from_dicts([row])[0]
    assert restored.control_type == "checkbox"
    assert "control_type" not in restored.to_dict()
    assert row["control_type"] is None
    with pytest.raises(ValueError, match="control_type"):
        CheckBox(control_type=None)


def test_CheckBox_legacy_instance_and_reassignment():
    control = CheckBox(checked=True)
    del control._control_type
    assert control.control_type == "checkbox"
    control.control_type = "radio"
    with pytest.raises(ValueError, match="control_type"):
        control.control_type = "text"
    assert control.to_dict()["control_type"] == "radio"


@pytest.mark.parametrize("control_type", ["", "text", "Radio", True, False])
@pytest.mark.parametrize("deserialize", [False, True])
def test_CheckBox_rejects_unsupported_control_types(control_type, deserialize):
    with pytest.raises(ValueError, match="control_type must be 'checkbox' or 'radio'"):
        if deserialize:
            elements_from_dicts(
                [{"type": "CheckBox", "checked": False, "control_type": control_type}]
            )
        else:
            CheckBox(control_type=control_type)


def test_apply_raises_if_func_does_not_produce_string():
    def bad_cleaner(s: str):
        return 1

    text_element = Text(text="[1] A Textbook on Crocodile Habitats")

    with pytest.raises(ValueError, match="Cleaner produced a non-string output."):
        text_element.apply(bad_cleaner)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("coordinates", "orientation1", "orientation2", "expected_coords"),
    [
        (
            ((1, 2), (1, 4), (3, 4), (3, 2)),
            Orientation.CARTESIAN,
            Orientation.CARTESIAN,
            ((10, 20), (10, 40), (30, 40), (30, 20)),
        ),
        (
            ((1, 2), (1, 4), (3, 4), (3, 2)),
            Orientation.CARTESIAN,
            Orientation.SCREEN,
            ((10, 1980), (10, 1960), (30, 1960), (30, 1980)),
        ),
        (
            ((1, 2), (1, 4), (3, 4), (3, 2)),
            Orientation.SCREEN,
            Orientation.CARTESIAN,
            ((10, 1980), (10, 1960), (30, 1960), (30, 1980)),
        ),
        (
            ((1, 2), (1, 4), (3, 4), (3, 2)),
            Orientation.SCREEN,
            Orientation.SCREEN,
            ((10, 20), (10, 40), (30, 40), (30, 20)),
        ),
    ],
)
def test_convert_coordinates_to_new_system(
    coordinates: Points,
    orientation1: Orientation,
    orientation2: Orientation,
    expected_coords: Points,
):
    coord1 = CoordinateSystem(100, 200)
    coord1.orientation = orientation1
    coord2 = CoordinateSystem(1000, 2000)
    coord2.orientation = orientation2
    element = Element(coordinates=coordinates, coordinate_system=coord1)

    new_coords = element.convert_coordinates_to_new_system(coord2)

    assert new_coords is not None
    for new_coord, expected in zip(new_coords, expected_coords):
        assert new_coord == pytest.approx(expected)  # pyright: ignore[reportUnknownMemberType]
    element.convert_coordinates_to_new_system(coord2, in_place=True)
    assert element.metadata.coordinates is not None
    assert element.metadata.coordinates.points is not None
    for new_coord, expected in zip(element.metadata.coordinates.points, expected_coords):
        assert new_coord == pytest.approx(expected)  # pyright: ignore[reportUnknownMemberType]
    assert element.metadata.coordinates.system == coord2


def test_convert_coordinate_to_new_system_none():
    element = Element(coordinates=None, coordinate_system=None)
    coord = CoordinateSystem(100, 200)
    coord.orientation = Orientation.SCREEN
    assert element.convert_coordinates_to_new_system(coord) is None


def test_element_constructor_coordinates_all_present():
    coordinates = ((1, 2), (1, 4), (3, 4), (3, 2))
    coordinate_system = RelativeCoordinateSystem()
    element = Element(coordinates=coordinates, coordinate_system=coordinate_system)
    expected_coordinates_metadata = CoordinatesMetadata(
        points=coordinates,
        system=coordinate_system,
    )
    assert element.metadata.coordinates == expected_coordinates_metadata


def test_element_constructor_coordinates_points_absent():
    with pytest.raises(ValueError) as exc_info:
        Element(coordinate_system=RelativeCoordinateSystem())
    assert (
        str(exc_info.value)
        == "Coordinates points should not exist without coordinates system and vice versa."
    )


def test_element_constructor_coordinates_system_absent():
    with pytest.raises(ValueError) as exc_info:
        Element(coordinates=((1, 2), (1, 4), (3, 4), (3, 2)))
    assert (
        str(exc_info.value)
        == "Coordinates points should not exist without coordinates system and vice versa."
    )


def test_coordinate_metadata_serdes():
    coordinates = ((1, 2), (1, 4), (3, 4), (3, 2))
    coordinate_system = RelativeCoordinateSystem()
    coordinates_metadata = CoordinatesMetadata(points=coordinates, system=coordinate_system)
    expected_schema = {
        "layout_height": 1,
        "layout_width": 1,
        "points": ((1, 2), (1, 4), (3, 4), (3, 2)),
        "system": "RelativeCoordinateSystem",
    }
    coordinates_metadata_dict = coordinates_metadata.to_dict()
    assert coordinates_metadata_dict == expected_schema
    assert CoordinatesMetadata.from_dict(coordinates_metadata_dict) == coordinates_metadata


def test_element_to_dict():
    coordinates = ((1, 2), (1, 4), (3, 4), (3, 2))
    coordinate_system = RelativeCoordinateSystem()
    element = Element(
        element_id="awt32t1",
        coordinates=coordinates,
        coordinate_system=coordinate_system,
    )

    assert element.to_dict() == {
        "metadata": {
            "coordinates": {
                "layout_height": 1,
                "layout_width": 1,
                "points": ((1, 2), (1, 4), (3, 4), (3, 2)),
                "system": "RelativeCoordinateSystem",
            },
        },
        "type": None,
        "text": "",
        "element_id": "awt32t1",
    }


class DescribeElementMetadata:
    """Unit-test suite for `unstructured.documents.elements.ElementMetadata`."""

    # -- It can be constructed with known keyword arguments. In particular, including a non-known
    # -- keyword argument produces a type-error at development time and raises an exception at
    # -- runtime. This catches typos before they reach production.

    def it_detects_unknown_constructor_args_at_both_development_time_and_runtime(self):
        with pytest.raises(TypeError, match="got an unexpected keyword argument 'file_name'"):
            ElementMetadata(file_name="memo.docx")  # pyright: ignore[reportCallIssue]

    @pytest.mark.parametrize(
        "file_path",
        [
            pathlib.Path("documents/docx") / "memos" / "memo-2023-11-10.docx",
            "documents/docx/memos/memo-2023-11-10.docx",
        ],
    )
    def it_accommodates_either_a_pathlib_Path_or_str_for_its_filename_arg(
        self, file_path: pathlib.Path | str
    ):
        meta = ElementMetadata(filename=file_path)

        assert meta.file_directory == "documents/docx/memos"
        assert meta.filename == "memo-2023-11-10.docx"

    def it_leaves_both_filename_and_file_directory_None_when_neither_is_specified(self):
        meta = ElementMetadata()

        assert meta.file_directory is None
        assert meta.filename is None

    @pytest.mark.parametrize("file_path", [pathlib.Path("memo.docx"), "memo.docx"])
    def and_it_leaves_file_directory_None_when_not_specified_and_filename_is_not_a_path(
        self, file_path: pathlib.Path | str
    ):
        meta = ElementMetadata(filename=file_path)

        assert meta.file_directory is None
        assert meta.filename == "memo.docx"

    def and_it_splits_off_directory_path_from_its_filename_arg_when_it_is_a_file_path(self):
        meta = ElementMetadata(filename="documents/docx/memo-2023-11-11.docx")

        assert meta.file_directory == "documents/docx"
        assert meta.filename == "memo-2023-11-11.docx"

    def but_it_prefers_a_specified_file_directory_when_filename_also_contains_a_path(self):
        meta = ElementMetadata(filename="tmp/staging/memo.docx", file_directory="documents/docx")

        assert meta.file_directory == "documents/docx"
        assert meta.filename == "memo.docx"

    # -- It knows the types of its known members so type-checking support is available. --

    def it_knows_the_types_of_its_known_members_so_type_checking_support_is_available(self):
        ElementMetadata(
            category_depth="2",  # pyright: ignore[reportArgumentType]
            file_directory=True,  # pyright: ignore[reportArgumentType]
            text_as_html=42,  # pyright: ignore[reportArgumentType]
        )
        # -- it does not check types at runtime however (choosing to avoid validation overhead) --

    # -- It only stores a field's value when it is not None. --

    def it_returns_the_value_of_an_attribute_it_has(self):
        meta = ElementMetadata(url="https://google.com")
        assert "url" in meta.__dict__
        assert meta.url == "https://google.com"

    def and_it_returns_None_for_a_known_attribute_it_does_not_have(self):
        meta = ElementMetadata()
        assert "url" not in meta.__dict__
        assert meta.url is None

    def but_it_raises_AttributeError_for_an_unknown_attribute_it_does_not_have(self):
        meta = ElementMetadata()
        assert "coefficient" not in meta.__dict__
        with pytest.raises(AttributeError, match="object has no attribute 'coefficient'"):
            meta.coefficient

    def it_stores_a_non_None_field_value_when_assigned(self):
        meta = ElementMetadata()
        assert "file_directory" not in meta.__dict__
        meta.file_directory = "tmp/"
        assert "file_directory" in meta.__dict__
        assert meta.file_directory == "tmp/"

    def it_removes_a_field_when_None_is_assigned_to_it(self):
        meta = ElementMetadata(file_directory="tmp/")
        assert "file_directory" in meta.__dict__
        assert meta.file_directory == "tmp/"

        meta.file_directory = None
        assert "file_directory" not in meta.__dict__
        assert meta.file_directory is None

    # -- It can serialize itself to a dict -------------------------------------------------------

    def it_can_serialize_itself_to_a_dict(self):
        meta = ElementMetadata(
            category_depth=1,
            file_directory="tmp/",
            page_number=2,
            text_as_html="<table></table>",
            url="https://google.com",
        )
        assert meta.to_dict() == {
            "category_depth": 1,
            "file_directory": "tmp/",
            "page_number": 2,
            "text_as_html": "<table></table>",
            "url": "https://google.com",
        }

    def and_it_serializes_a_coordinates_sub_object_to_a_dict_when_it_is_present(self):
        meta = ElementMetadata(
            category_depth=1,
            coordinates=CoordinatesMetadata(
                points=((2, 2), (1, 4), (3, 4), (3, 2)),
                system=RelativeCoordinateSystem(),
            ),
            page_number=2,
        )
        assert meta.to_dict() == {
            "category_depth": 1,
            "coordinates": {
                "layout_height": 1,
                "layout_width": 1,
                "points": ((2, 2), (1, 4), (3, 4), (3, 2)),
                "system": "RelativeCoordinateSystem",
            },
            "page_number": 2,
        }

    def and_it_serializes_a_data_source_sub_object_to_a_dict_when_it_is_present(self):
        meta = ElementMetadata(
            category_depth=1,
            data_source=DataSourceMetadata(
                url="https://www.nih.gov/about-nih/who-we-are/nih-director",
                date_created="2023-11-09",
            ),
            page_number=2,
        )
        assert meta.to_dict() == {
            "category_depth": 1,
            "data_source": {
                "url": "https://www.nih.gov/about-nih/who-we-are/nih-director",
                "date_created": "2023-11-09",
            },
            "page_number": 2,
        }

    def and_it_round_trips_an_enrichment_origins_dict_of_lists_through_a_dict(self):
        enrichment_origins = {
            "text": [
                {"type": "enrichment_foo", "provider": "provider_a", "model": "model_x"},
                {"type": "enrichment_bar", "provider": "provider_a", "model": "model_x"},
            ],
            "embeddings": [
                {"type": "enrichment_baz", "provider": "provider_b", "model": "model_y"},
            ],
        }
        meta = ElementMetadata(enrichment_origins=enrichment_origins)

        # -- it serializes verbatim (no special-casing needed) --
        assert meta.to_dict()["enrichment_origins"] == enrichment_origins
        # -- and rehydrates to an equal value --
        assert ElementMetadata.from_dict(meta.to_dict()).enrichment_origins == enrichment_origins

    def and_it_serializes_an_orig_elements_sub_object_to_base64_when_it_is_present(self):
        elements = assign_hash_ids([Title("Lorem"), Text("Lorem Ipsum")])
        meta = ElementMetadata(
            category_depth=1,
            orig_elements=elements,
            page_number=2,
        )

        meta_dict = meta.to_dict()

        assert meta_dict["category_depth"] == 1
        assert meta_dict["page_number"] == 2
        # Verify the orig_elements value is a base64 string that round-trips correctly.
        # We don't compare the exact compressed bytes because zlib output varies across
        # implementations (e.g. standard zlib vs zlib-ng).
        assert isinstance(meta_dict["orig_elements"], str)
        restored = elements_from_base64_gzipped_json(meta_dict["orig_elements"])
        assert len(restored) == 2
        assert restored[0].text == "Lorem"
        assert restored[1].text == "Lorem Ipsum"

    def and_it_does_not_deep_copy_the_sub_objects_it_reserializes(self):
        """`to_dict()` replaces `orig_elements` with its base64 form, so copying it first is waste.

        On a chunk, `orig_elements` holds every source element of that chunk, so the discarded copy
        dominated the cost of serializing it.
        """
        meta = ElementMetadata(
            orig_elements=assign_hash_ids([Title("Lorem"), Text("Lorem Ipsum")]),
            page_number=2,
        )
        copied_dicts = []
        real_deepcopy = copy.deepcopy

        def recording_deepcopy(x, memo=None):
            if isinstance(x, dict):
                copied_dicts.append(x)
            return real_deepcopy(x, memo)

        with patch.object(copy, "deepcopy", recording_deepcopy):
            meta.to_dict()

        assert copied_dicts, "expected `to_dict()` to copy its remaining fields"
        assert all(
            separately_serialized_field not in copied
            for copied in copied_dicts
            for separately_serialized_field in ElementMetadata.SEPARATELY_SERIALIZED_FIELD_NAMES
        )

    def and_it_emits_the_separately_serialized_fields_in_their_declared_position(self):
        """A field's key position must not depend on whether it gets a separate serialized form.

        `Element.to_dict()` output is written verbatim by consumers that do not sort keys, so
        moving `coordinates`, `data_source`, `orig_elements` or `key_value_pairs` to the end of the
        dict changes the bytes they write.
        """
        meta = ElementMetadata(
            coordinates=CoordinatesMetadata(
                points=((2, 2), (1, 4), (3, 4), (3, 2)), system=RelativeCoordinateSystem()
            ),
            data_source=DataSourceMetadata(url="https://example.com"),
            filetype="text/plain",
            languages=["eng"],
            orig_elements=assign_hash_ids([Title("Lorem"), Text("Lorem Ipsum")]),
            page_number=2,
        )

        assert list(meta.to_dict()) == [
            "coordinates",
            "data_source",
            "filetype",
            "languages",
            "orig_elements",
            "page_number",
        ]

    def and_it_serializes_orig_elements_the_same_way_on_every_call(self):
        """Two `to_dict()` calls on one metadata must agree on the ids of its `orig_elements`.

        `Element.id` mints a uuid on first access and caches it on that instance. Copying the
        elements meant each call materialized ids on throwaway copies, so consecutive
        serializations of one chunk reported different ids for the same source elements.
        """
        meta = ElementMetadata(orig_elements=[Title("Lorem"), Text("Lorem Ipsum")])

        assert meta.to_dict()["orig_elements"] == meta.to_dict()["orig_elements"]

    @pytest.mark.parametrize(
        "orig_element",
        [
            Text(
                "Lorem",
                metadata=ElementMetadata(
                    coordinates=CoordinatesMetadata(
                        points=((1.234, 2.345), (1.234, 4.567), (3.456, 4.567), (3.456, 2.345)),
                        system=RelativeCoordinateSystem(),
                    )
                ),
            ),
            Text("Lorem", metadata=ElementMetadata(detection_class_prob=0.123456)),
        ],
        ids=["coordinates", "detection_class_prob"],
    )
    def and_that_holds_for_elements_whose_precision_still_has_to_be_rounded(self, orig_element):
        """Rounding an element's precision requires a copy, and the copy must not take the id.

        `Element.id` caches on first access, so an element that still goes through the copy would
        otherwise mint a new uuid on the throwaway each time. Every hi_res-partitioned element
        carries coordinates, so this is the common case rather than the corner one.
        """
        meta = ElementMetadata(orig_elements=[orig_element])

        assert meta.to_dict()["orig_elements"] == meta.to_dict()["orig_elements"]

    def but_unlike_in_ElementMetadata_unknown_fields_in_sub_objects_are_ignored(self):
        """Metadata sub-objects ignore fields they do not explicitly define.

        This is _not_ the case for ElementMetadata itself where an non-known field is welcomed as a
        user-defined ad-hoc metadata field.
        """
        element_metadata = {
            "new_field": "hello",
            "data_source": {
                "new_field": "world",
            },
            "coordinates": {
                "new_field": "foo",
            },
        }

        metadata = ElementMetadata.from_dict(element_metadata)
        metadata_dict = metadata.to_dict()

        assert "new_field" in metadata_dict
        assert "new_field" not in metadata_dict["coordinates"]
        assert "new_field" not in metadata_dict["data_source"]

    # -- It can deserialize itself from a dict ---------------------------------------------------

    def it_can_deserialize_itself_from_a_dict(self):
        meta_dict = {
            "category_depth": 1,
            "coefficient": 0.58,
            "coordinates": {
                "layout_height": 4,
                "layout_width": 2,
                "points": ((1, 2), (1, 4), (3, 4), (3, 2)),
                "system": "RelativeCoordinateSystem",
            },
            "data_source": {
                "url": "https://www.nih.gov/about-nih/who-we-are/nih-director",
                "date_created": "2023-11-09",
            },
            "languages": ["eng"],
        }

        meta = ElementMetadata.from_dict(meta_dict)

        # -- known fields present in dict are present in meta --
        assert meta.category_depth == 1

        # -- known sub-object fields present in dict are present in meta --
        assert meta.coordinates == CoordinatesMetadata(
            points=((1, 2), (1, 4), (3, 4), (3, 2)),
            system=RelativeCoordinateSystem(),
        )
        assert meta.data_source == DataSourceMetadata(
            url="https://www.nih.gov/about-nih/who-we-are/nih-director",
            date_created="2023-11-09",
        )

        # -- known fields absent from dict report None but are not present in meta --
        assert meta.file_directory is None
        assert "file_directory" not in meta.__dict__

        # -- non-known fields present in dict are present in meta (we have no way to tell whether
        # -- they are "ad-hoc" or not because we lack indication of user-intent)
        assert meta.coefficient == 0.58

        # -- ad-hoc fields absent from dict raise on attempted access --
        with pytest.raises(AttributeError, match="ntMetadata' object has no attribute 'quotient'"):
            meta.quotient

        # -- but that can be worked around by end-user --
        assert (meta.quotient if hasattr(meta, "quotient") else None) is None

        # -- mutating a mutable (collection) field does not affect the original value --
        assert isinstance(meta.languages, list)
        assert meta.languages == ["eng"]
        meta.languages.append("spa")
        assert meta.languages == ["eng", "spa"]
        assert meta_dict["languages"] == ["eng"]

    # -- It allows downstream users to add an arbitrary new member by assignment. ----------------

    def it_allows_an_end_user_to_add_an_arbitrary_field(self):
        meta = ElementMetadata()
        meta.foobar = 7
        assert "foobar" in meta.__dict__
        assert meta.foobar == 7

    def and_fields_so_added_appear_in_the_metadata_JSON(self):
        meta = ElementMetadata()
        meta.foobar = 7
        assert meta.to_dict() == {"foobar": 7}

    def and_it_removes_an_end_user_field_when_it_is_assigned_None(self):
        meta = ElementMetadata()
        meta.foobar = 7
        assert "foobar" in meta.__dict__
        meta.foobar = None
        assert "foobar" not in meta.__dict__
        with pytest.raises(
            AttributeError, match="'ElementMetadata' object has no attribute 'foobar'"
        ):
            meta.foobar

    # -- It can update itself from another instance ----------------------------------------------

    def it_can_update_itself_from_another_instance(self):
        meta = ElementMetadata(category_depth=1, page_number=1)
        meta.coefficient = 0.58
        meta.stem_length = 18
        other = ElementMetadata(file_directory="tmp/", page_number=2)
        other.quotient = 1.4
        other.stem_length = 20

        meta.update(other)

        # -- known-fields present on self but not other are unchanged --
        assert meta.category_depth == 1
        # -- known-fields present on other but not self are added --
        assert meta.file_directory == "tmp/"
        # -- known-fields present on both self and other are updated --
        assert meta.page_number == 2
        # -- ad-hoc-fields present on self but not other are unchanged --
        assert meta.coefficient == 0.58
        # -- ad-hoc-fields present on other but not self are added --
        assert meta.quotient == 1.4
        # -- ad-hoc-fields present on both self and other are updated --
        assert meta.stem_length == 20
        # -- other is left unchanged --
        assert other.category_depth is None
        assert other.file_directory == "tmp/"
        assert other.page_number == 2
        assert other.text_as_html is None
        assert other.url is None
        assert other.quotient == 1.4
        assert other.stem_length == 20
        with pytest.raises(AttributeError, match="etadata' object has no attribute 'coefficient'"):
            other.coefficient

    def but_it_raises_on_attempt_to_update_from_a_non_ElementMetadata_object(self):
        meta = ElementMetadata()
        with pytest.raises(ValueError, match=r"ate\(\)' must be an instance of 'ElementMetadata'"):
            meta.update({"coefficient": "0.56"})  # pyright: ignore[reportArgumentType]

    # -- It knows when it is equal to another instance -------------------------------------------

    def it_is_equal_to_another_instance_with_the_same_known_field_values(self):
        meta = ElementMetadata(
            category_depth=1,
            coordinates=CoordinatesMetadata(
                points=((1, 2), (1, 4), (3, 4), (3, 2)),
                system=RelativeCoordinateSystem(),
            ),
            data_source=DataSourceMetadata(
                url="https://www.nih.gov/about-nih/who-we-are/nih-director",
                date_created="2023-11-08",
            ),
            file_directory="tmp/",
            languages=["eng"],
            page_number=2,
            text_as_html="<table></table>",
            url="https://google.com",
        )
        assert meta == ElementMetadata(
            category_depth=1,
            coordinates=CoordinatesMetadata(
                points=((1, 2), (1, 4), (3, 4), (3, 2)),
                system=RelativeCoordinateSystem(),
            ),
            data_source=DataSourceMetadata(
                url="https://www.nih.gov/about-nih/who-we-are/nih-director",
                date_created="2023-11-08",
            ),
            file_directory="tmp/",
            languages=["eng"],
            page_number=2,
            text_as_html="<table></table>",
            url="https://google.com",
        )

    def but_it_is_never_equal_to_a_non_ElementMetadata_object(self):
        class NotElementMetadata:
            pass

        meta = ElementMetadata()
        other = NotElementMetadata()

        # -- all the "fields" are the same --
        assert meta.__dict__ == other.__dict__
        # -- but it is rejected solely because its type is different --
        assert meta != other

    def it_is_equal_to_another_instance_with_the_same_ad_hoc_field_values(self):
        meta = ElementMetadata(category_depth=1)
        meta.coefficient = 0.58
        other = ElementMetadata(category_depth=1)
        other.coefficient = 0.58

        assert meta == other

    def but_it_is_not_equal_to_an_instance_with_ad_hoc_fields_that_differ(self):
        meta = ElementMetadata(category_depth=1)
        meta.coefficient = 0.58
        other = ElementMetadata(category_depth=1)
        other.coefficient = 0.72

        assert meta != other

    def it_is_not_equal_when_a_list_field_contains_different_items(self):
        meta = ElementMetadata(languages=["eng"])
        assert meta != ElementMetadata(languages=["eng", "spa"])

    def and_it_is_not_equal_when_the_coordinates_sub_object_field_differs(self):
        meta = ElementMetadata(
            coordinates=CoordinatesMetadata(
                points=((1, 2), (1, 4), (3, 4), (3, 2)),
                system=RelativeCoordinateSystem(),
            )
        )
        assert meta != ElementMetadata(
            coordinates=CoordinatesMetadata(
                points=((2, 2), (2, 4), (3, 4), (4, 2)),
                system=RelativeCoordinateSystem(),
            )
        )

    def and_it_is_not_equal_when_the_data_source_sub_object_field_differs(self):
        meta = ElementMetadata(
            data_source=DataSourceMetadata(
                url="https://www.nih.gov/about-nih/who-we-are/nih-director",
                date_created="2023-11-08",
            )
        )
        assert meta != ElementMetadata(
            data_source=DataSourceMetadata(
                url="https://www.nih.gov/about-nih/who-we-are/nih-director",
                date_created="2023-11-09",
            )
        )

    # -- There is a consolidation-strategy for all known fields ----------------------------------

    def it_can_find_the_consolidation_strategy_for_each_of_its_known_fields(self):
        metadata = ElementMetadata()
        metadata_field_names = sorted(metadata._known_field_names)
        consolidation_strategies = ConsolidationStrategy.field_consolidation_strategies()

        for field_name in metadata_field_names:
            assert field_name in consolidation_strategies, (
                f"ElementMetadata field `.{field_name}` does not have a consolidation strategy."
                f" Add one in `ConsolidationStrategy.field_consolidation_strategies()."
            )


def test_hash_ids_are_unique_when_a_page_is_not_contiguous_in_the_element_list():
    # GIVEN -- a list whose page numbers are not sorted, as happens when elements of two
    # partitions of the same document are combined
    elements: list[Element] = [
        Text(text="Section", metadata=ElementMetadata(page_number=1)),
        Text(text="Interlude", metadata=ElementMetadata(page_number=2)),
        Text(text="Section", metadata=ElementMetadata(page_number=1)),
    ]

    # WHEN
    updated_elements = assign_and_map_hash_ids(copy.deepcopy(elements))

    # THEN -- the third element is the second element of page 1 and must not collide with the
    # first element of page 1, which also says "Section"
    ids = [element.id for element in updated_elements]
    assert len(ids) == len(set(ids)), "Recalculated IDs must be unique."


def test_hash_ids_keep_preserved_ids_and_do_not_shift_the_ids_of_other_elements():
    elements: list[Element] = [
        Text(text="Before", metadata=ElementMetadata(page_number=1)),
        Table(text="a b", element_id="serialized-table", metadata=ElementMetadata(page_number=1)),
        Text(text="After", metadata=ElementMetadata(page_number=1, parent_id="serialized-table")),
    ]
    all_hashed = assign_and_map_hash_ids(copy.deepcopy(elements))

    updated = assign_and_map_hash_ids(copy.deepcopy(elements), preserved_ids={"serialized-table"})

    assert [e.id for e in updated] == [all_hashed[0].id, "serialized-table", all_hashed[2].id]
    assert updated[2].metadata.parent_id == "serialized-table"


def test_hash_ids_rehash_an_element_whose_hash_matches_a_preserved_id():
    # -- the text at position 1 hashes to exactly the id the table was serialized with --
    table_id = Text(text="a b", metadata=ElementMetadata(page_number=1)).id_to_hash(1)
    elements: list[Element] = [
        Table(text="a b", element_id=table_id, metadata=ElementMetadata(page_number=1)),
        Text(text="a b", metadata=ElementMetadata(page_number=1)),
        Text(text="Child", metadata=ElementMetadata(page_number=1, parent_id=table_id)),
    ]

    updated = assign_and_map_hash_ids(elements, preserved_ids={table_id})

    assert updated[0].id == table_id
    assert updated[1].id != table_id
    assert updated[2].metadata.parent_id == table_id
    ids = [e.id for e in updated]
    assert len(set(ids)) == len(ids)


def test_hash_ids_rehash_does_not_reproduce_the_hash_of_an_element_on_another_page():
    # -- the fallback hash must not match an ordinary one: page 1 with sequence 10 and page 11
    # -- with sequence 0 give the same hash input when they are joined with no separator --
    def md(page: int) -> ElementMetadata:
        return ElementMetadata(page_number=page)

    # -- the table was third on its page in the input --
    table_id = Text(text="a b", metadata=md(1)).id_to_hash(2)
    elements: list[Element] = [
        Text(text="Before", metadata=md(1)),
        Table(text="a b", element_id=table_id, metadata=md(1)),
        Text(text="a b", metadata=md(1)),
        *[Text(text=f"filler {i}", metadata=md(1)) for i in range(6)],
        Text(text="a b", metadata=md(11)),
    ]

    ids = [e.id for e in assign_and_map_hash_ids(elements, preserved_ids={table_id})]

    assert ids[1] == table_id
    assert len(set(ids)) == len(ids)


def test_hash_ids_keep_a_shared_preserved_id_only_on_the_first_element():
    elements: list[Element] = [
        Table(text="a b", element_id="shared", metadata=ElementMetadata(page_number=1)),
        Text(text="Child", metadata=ElementMetadata(page_number=1, parent_id="shared")),
        Table(text="a b", element_id="shared", metadata=ElementMetadata(page_number=1)),
    ]

    updated = assign_and_map_hash_ids(elements, preserved_ids={"shared"})

    assert updated[0].id == "shared"
    assert updated[2].id not in {"shared", updated[1].id}
    assert updated[1].metadata.parent_id == "shared"


def test_hash_ids_do_not_keep_an_empty_preserved_id():
    elements: list[Element] = [
        Text(text="Before", metadata=ElementMetadata(page_number=1)),
        Table(text="a b", element_id="", metadata=ElementMetadata(page_number=1)),
    ]

    updated = assign_and_map_hash_ids(elements, preserved_ids={""})

    assert updated[1].id
    assert updated[1].id != updated[0].id


def test_hash_ids_do_not_rehash_a_colliding_hash_when_nothing_is_preserved():
    # -- page number and position are joined without a separator, so the 11th element on page 1
    # -- and the first element on page 11 hash alike when their text matches --
    filler = [Text(f"filler {i}", metadata=ElementMetadata(page_number=1)) for i in range(10)]
    shared = Title("Notes", metadata=ElementMetadata(page_number=1)).id_to_hash(10)
    first = Title("Notes", element_id=shared, metadata=ElementMetadata(page_number=1))
    child = Text("body", metadata=ElementMetadata(page_number=1, parent_id=shared))
    second = Title("Notes", element_id=shared, metadata=ElementMetadata(page_number=11))

    assign_and_map_hash_ids([*filler, first, child, second])

    assert (first.id, second.id, child.metadata.parent_id) == (shared, shared, shared)


def test_hash_ids_are_unique_for_duplicate_elements():
    # GIVEN
    parent = Text(text="Parent", metadata=ElementMetadata(page_number=1))
    elements: list[Element] = [
        parent,
        Text(text="Element", metadata=ElementMetadata(page_number=1, parent_id=parent.id)),
        Text(text="Element", metadata=ElementMetadata(page_number=1, parent_id=parent.id)),
    ]

    # WHEN
    updated_elements = assign_and_map_hash_ids(copy.deepcopy(elements))
    ids = [element.id for element in updated_elements]

    # THEN
    assert len(ids) == len(set(ids)), "Recalculated IDs must be unique."
    assert elements[1].metadata.parent_id == elements[2].metadata.parent_id

    for idx, updated_element in enumerate(updated_elements):
        assert updated_element.id != elements[idx].id, "IDs haven't changed after recalculation"
        if updated_element.metadata.parent_id is not None:
            assert updated_element.metadata.parent_id in ids, "Parent ID not in the list of IDs"
            assert updated_element.metadata.parent_id != elements[idx].metadata.parent_id, (
                "Parent ID hasn't changed after recalculation"
            )


def test_hash_ids_can_handle_duplicated_element_instances():
    # GIVEN
    parent = Text(text="Parent", metadata=ElementMetadata(page_number=1))
    element = Text(text="Element", metadata=ElementMetadata(page_number=1, parent_id=parent.id))
    elements: list[Element] = [parent, element, element]

    # WHEN
    updated_elements = assign_and_map_hash_ids(copy.deepcopy(elements))
    ids = [element.id for element in updated_elements]

    # THEN
    assert len(ids) == len(set(ids)) + 1, "One element is duplicated so uniques should be one less."
    assert elements[1].metadata.parent_id == elements[2].metadata.parent_id


def test_hash_ids_are_deterministic():
    parent = Text(text="Parent", metadata=ElementMetadata(page_number=1))
    elements: list[Element] = [
        parent,
        Text(text="Element", metadata=ElementMetadata(page_number=1, parent_id=parent.id)),
        Text(text="Element", metadata=ElementMetadata(page_number=1, parent_id=parent.id)),
    ]

    updated_elements = assign_and_map_hash_ids(elements)
    ids = [element.id for element in updated_elements]
    parent_ids = [element.metadata.parent_id for element in updated_elements]

    assert ids == [
        "ea9eb7e80383c190f8cafce1ad666624",
        "4112a8d24886276e18e759d06956021b",
        "eba84bbe7f03e8b91a1527323040ee3d",
    ]
    assert parent_ids == [
        None,
        "ea9eb7e80383c190f8cafce1ad666624",
        "ea9eb7e80383c190f8cafce1ad666624",
    ]


@pytest.mark.parametrize(
    ("text", "sequence_number", "filename", "page_number", "expected_hash"),
    [
        # -- pdf files support page numbers --
        ("foo", 1, "foo.pdf", 1, "4bb264eb23ceb44cd8fcc5af44f8dc71"),
        ("foo", 2, "foo.pdf", 1, "75fc1de48cf724ec00aa8d1c5a0d3758"),
        # -- txt files don't have a page number --
        ("some text", 0, "some.txt", None, "1a2627b5760c06b1440102f11a1edb0f"),
        ("some text", 1, "some.txt", None, "e3fd10d867c4a1c0264dde40e3d7e45a"),
    ],
)
def test_id_to_hash_calculates(
    text: str, sequence_number: int, filename: str, page_number: int | None, expected_hash: str
):
    element = Text(
        text=text,
        metadata=ElementMetadata(filename=filename, page_number=page_number),
    )
    assert element.id_to_hash(sequence_number) == expected_hash, "Returned ID does not match"
    assert element.id == expected_hash, "ID should be set"


def test_formskeysvalues_reads_saves():
    filename = example_doc_path("test_evaluate_files/unstructured_output/form.json")
    as_read = partition_json(filename=filename)
    tmp_file = io.StringIO()
    json.dump([element.to_dict() for element in as_read], tmp_file)
    tmp_file.seek(0)
    as_read_2 = partition_json(file=tmp_file)  # type: ignore[arg-type]
    assert as_read == as_read_2


class DescribeElementMetadataFromDictSanitization:
    """`text_as_html` is an HTML sink, so rehydrating it from a dict sanitizes it."""

    @pytest.mark.parametrize(
        ("payload", "marker"),
        [
            ('<img src="x" onerror="alert(1)">', "onerror"),
            ('<svg onload="alert(1)"></svg>', "onload"),
            ('<a href="javascript:alert(1)">x</a>', "javascript:"),
            ('<span onmouseover="alert(1)">x</span>', "onmouseover"),
            ("<script>alert(1)</script>", "<script"),
        ],
    )
    def it_sanitizes_text_as_html(self, payload: str, marker: str):
        meta = ElementMetadata.from_dict(
            {"text_as_html": f"<table><tr><th>{payload}H</th></tr><tr><td>b</td></tr></table>"}
        )

        assert meta.text_as_html is not None
        assert marker not in meta.text_as_html
        assert "<th>" in meta.text_as_html
        assert "<td>b</td>" in meta.text_as_html

    def it_keeps_the_structure_of_a_clean_table(self):
        table = (
            '<table><thead><tr><th colspan="2">H</th></tr></thead>'
            '<tbody><tr><td rowspan="2">a</td><td>b</td></tr></tbody></table>'
        )
        assert ElementMetadata.from_dict({"text_as_html": table}).text_as_html == table

    @skip_if_parser_drops_control_characters
    def it_replaces_a_control_character_in_a_cell_and_keeps_the_table(self):
        table = "<table><tr><td>one\x0btwo</td><td>b</td></tr></table>"
        assert ElementMetadata.from_dict({"text_as_html": table}).text_as_html == (
            "<table><tr><td>one two</td><td>b</td></tr></table>"
        )

    @pytest.mark.parametrize("value", [["<img src=x onerror=alert(1)>"], {"x": "<script>"}, 7])
    def it_does_not_keep_a_text_as_html_that_is_not_a_string(self, value: object):
        assert ElementMetadata.from_dict({"text_as_html": value}).text_as_html is None

    def and_the_round_trip_helper_expects_the_same_rewrite_including_in_orig_elements(self):
        nested = Text("n", metadata=ElementMetadata(text_as_html="<p>it&#x27;s</p>"))
        outer = Text("o", metadata=ElementMetadata(orig_elements=[nested]))
        outer.metadata.text_as_html = 7  # pyright: ignore[reportAttributeAccessIssue]

        assert_round_trips_through_JSON([outer])

    def and_the_round_trip_helper_expects_the_same_rewrite_in_key_value_pair_custom_elements(self):
        def kv_text(html: str) -> Text:
            return Text(
                "c", element_id=html[:3] + "id", metadata=ElementMetadata(text_as_html=html)
            )

        form = Text("f")
        form.metadata.key_value_pairs = [
            {
                "key": {
                    "text": "k",
                    "layout_element_id": None,
                    "custom_element": kv_text("<p>it&#x27;s</p>"),
                },
                "value": {
                    "text": "v",
                    "layout_element_id": None,
                    "custom_element": kv_text("<p>a&#x27;b</p>"),
                },
                "confidence": 0.5,
            }
        ]

        assert_round_trips_through_JSON([form])

    def it_leaves_a_text_as_html_of_None_alone(self):
        assert ElementMetadata.from_dict({"text_as_html": None}).text_as_html is None

    def it_sanitizes_text_as_html_when_partition_json_rehydrates_a_table(self):
        payload = json.dumps(
            [
                {
                    "type": "Table",
                    "element_id": "a1",
                    "text": "x b",
                    "metadata": {
                        "text_as_html": (
                            "<table><thead><tr><th>"
                            '<img src="x" onerror="alert(document.cookie)">'
                            "</th></tr></thead><tr><td>b</td></tr></table>"
                        )
                    },
                }
            ]
        )

        (table,) = partition_json(text=payload)

        assert table.metadata.text_as_html is not None
        assert "onerror" not in table.metadata.text_as_html
        assert '<img src="x"/>' in table.metadata.text_as_html
