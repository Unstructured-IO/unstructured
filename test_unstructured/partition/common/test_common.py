import io
import logging
import os
import pathlib
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from tempfile import SpooledTemporaryFile, TemporaryDirectory, TemporaryFile
from threading import Barrier

import pytest
from PIL import Image
from unstructured_inference.constants import IsExtracted
from unstructured_inference.inference import layout
from unstructured_inference.inference.elements import TextRegion
from unstructured_inference.inference.layoutelement import LayoutElement

from test_unstructured.unit_utils import example_doc_path
from unstructured.documents.coordinates import PixelSpace
from unstructured.documents.elements import (
    TYPE_TO_TEXT_ELEMENT_MAP,
    CheckBox,
    CoordinatesMetadata,
    ElementMetadata,
    ElementType,
    FigureCaption,
    Header,
    ListItem,
    NarrativeText,
    Text,
    Title,
)
from unstructured.documents.elements import (
    Image as ImageElement,
)
from unstructured.partition.common import common


def test_rewind_if_spooled_rewinds_without_copying():
    with SpooledTemporaryFile(max_size=1, mode="w+b") as spooled_file:
        spooled_file.write(b"sample content")

        result = common.rewind_if_spooled(spooled_file)

        assert result is spooled_file
        assert result.tell() == 0
        assert result.read() == b"sample content"


@pytest.mark.parametrize("max_size", [0, 1])
def test_convert_to_bytes_reads_a_SpooledTemporaryFile_and_rewinds_it(max_size: int):
    with SpooledTemporaryFile(max_size=max_size) as spooled_file:
        spooled_file.write(b"sample content")

        assert common.convert_to_bytes(spooled_file) == b"sample content"
        assert spooled_file.tell() == 0


def test_convert_to_bytes_reads_any_seekable_binary_stream_and_rewinds_it():
    with TemporaryFile() as file:
        file.write(b"sample content")

        assert common.convert_to_bytes(file) == b"sample content"
        assert file.tell() == 0


def test_convert_to_bytes_reads_a_BufferedReader_without_a_path_name():
    file = io.BufferedReader(io.BytesIO(b"sample content"))

    assert common.convert_to_bytes(file) == b"sample content"
    assert file.tell() == 0


def test_convert_to_bytes_leaves_a_BufferedReader_over_a_file_descriptor_open():
    with TemporaryFile() as tmp:
        tmp.write(b"sample content")
        tmp.flush()
        file = io.BufferedReader(io.FileIO(tmp.fileno(), "rb", closefd=False))

        assert common.convert_to_bytes(file) == b"sample content"
        assert file.tell() == 0
        assert not tmp.closed
        os.fstat(tmp.fileno())


@pytest.mark.parametrize("mode", ["rb", "r"])
def test_convert_to_bytes_reads_a_file_opened_by_bytes_path_without_moving_it(
    tmp_path: pathlib.Path, mode: str
):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"sample content")

    with open(os.fsencode(path), mode) as file:
        file.read(3)
        position = file.tell()

        assert common.convert_to_bytes(file) == b"sample content"  # pyright: ignore[reportArgumentType]
        assert file.tell() == position


@pytest.mark.parametrize("text", [False, True])
def test_convert_to_bytes_reads_a_file_named_by_a_path_object_without_moving_it(
    tmp_path: pathlib.Path, text: bool
):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"sample content")
    reader = io.BufferedReader(io.FileIO(path))
    file = io.TextIOWrapper(reader, encoding="utf-8") if text else reader

    with file:
        file.read(3)
        position = file.tell()

        assert common.convert_to_bytes(file) == b"sample content"  # pyright: ignore[reportArgumentType]
        assert file.tell() == position


@pytest.mark.parametrize("mode", ["rb", "r"])
def test_convert_to_bytes_reads_a_pipe_that_cannot_seek(mode: str):
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        writer.write(b"sample content")

    with os.fdopen(read_fd, mode) as file:
        assert common.convert_to_bytes(file) == b"sample content"  # pyright: ignore[reportArgumentType]


def test_convert_to_bytes_keeps_text_already_buffered_from_a_text_pipe():
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        writer.write("sample content, café".encode("utf-8"))

    with os.fdopen(read_fd, "r", encoding="utf-8") as file:
        assert file.read(1) == "s"

        assert common.convert_to_bytes(file) == "ample content, café".encode("utf-8")  # pyright: ignore[reportArgumentType]


def test_convert_to_bytes_reads_bytes_from_a_text_file_opened_on_a_descriptor(
    tmp_path: pathlib.Path,
):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"sample content")

    with os.fdopen(os.open(path, os.O_RDONLY), "r", encoding="utf-8") as file:
        file.read(3)

        assert common.convert_to_bytes(file) == b"sample content"  # pyright: ignore[reportArgumentType]
        assert file.tell() == 0
        assert file.read() == "sample content"


def test_convert_to_bytes_raises_for_an_object_that_is_not_a_seekable_stream():
    with pytest.raises(ValueError, match="Invalid file-like object type"):
        common.convert_to_bytes(object())  # pyright: ignore[reportArgumentType]


class MockPageLayout(layout.PageLayout):
    def __init__(self, number: int, image: Image.Image):
        self.number = number
        self.image = image

    @property
    def elements(self):
        return [
            LayoutElement(
                type="Headline",
                text="Charlie Brown and the Great Pumpkin",
                bbox=None,
            ),
            LayoutElement(
                type="Subheadline",
                text="The Beginning",
                bbox=None,
            ),
            LayoutElement(
                type="Text",
                text="This time Charlie Brown had it really tricky...",
                bbox=None,
            ),
            LayoutElement(
                type="Title",
                text="Another book title in the same page",
                bbox=None,
            ),
        ]


class MockDocumentLayout(layout.DocumentLayout):
    @property
    def pages(self):
        return [
            MockPageLayout(number=1, image=Image.new("1", (1, 1))),
        ]


def test_normalize_layout_element_dict():
    layout_element = {
        "type": "Title",
        "coordinates": [[1, 2], [3, 4], [5, 6], [7, 8]],
        "coordinate_system": None,
        "text": "Some lovely text",
    }
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == Title(
        text="Some lovely text",
        coordinates=[[1, 2], [3, 4], [5, 6], [7, 8]],
        coordinate_system=coordinate_system,
    )


def test_normalize_layout_element_dict_caption():
    layout_element = {
        "type": "Figure",
        "coordinates": ((1, 2), (3, 4), (5, 6), (7, 8)),
        "text": "Some lovely text",
    }
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == ImageElement(
        text="Some lovely text",
        coordinates=((1, 2), (3, 4), (5, 6), (7, 8)),
        coordinate_system=coordinate_system,
    )


@pytest.mark.parametrize(
    ("element_type", "expected_type", "expected_depth"),
    [
        ("Title", Title, None),
        ("Headline", Title, 1),
        ("Subheadline", Title, 2),
        ("Header", Header, None),
    ],
)
def test_normalize_layout_element_headline(element_type, expected_type, expected_depth):
    layout_element = {
        "type": element_type,
        "coordinates": [[1, 2], [3, 4], [5, 6], [7, 8]],
        "text": "Some lovely text",
    }
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(layout_element, coordinate_system=coordinate_system)
    assert element.metadata.category_depth == expected_depth
    assert isinstance(element, expected_type)


def test_normalize_layout_element_dict_figure_caption():
    layout_element = {
        "type": "FigureCaption",
        "coordinates": [[1, 2], [3, 4], [5, 6], [7, 8]],
        "text": "Some lovely text",
    }
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == FigureCaption(
        text="Some lovely text",
        coordinates=[[1, 2], [3, 4], [5, 6], [7, 8]],
        coordinate_system=coordinate_system,
    )


def test_normalize_layout_element_dict_misc():
    layout_element = {
        "type": "Misc",
        "coordinates": [[1, 2], [3, 4], [5, 6], [7, 8]],
        "text": "Some lovely text",
    }
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == Text(
        text="Some lovely text",
        coordinates=[[1, 2], [3, 4], [5, 6], [7, 8]],
        coordinate_system=coordinate_system,
    )


def test_normalize_layout_element_layout_element():
    layout_element = LayoutElement.from_coords(
        type="Text",
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="Some lovely text",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == NarrativeText(
        text="Some lovely text",
        coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
        coordinate_system=coordinate_system,
    )


def test_normalize_layout_element_layout_element_narrative_text():
    layout_element = LayoutElement.from_coords(
        type="NarrativeText",
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="Some lovely text",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == NarrativeText(
        text="Some lovely text",
        coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
        coordinate_system=coordinate_system,
    )


@pytest.mark.parametrize(
    ("element_type", "expected_element_class"),
    TYPE_TO_TEXT_ELEMENT_MAP.items(),
)
def test_normalize_layout_element_layout_element_maps_to_appropriate_text_element(
    element_type: str,
    expected_element_class: type[Text],
):
    layout_element = LayoutElement.from_coords(
        type=element_type,
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="Some lovely text",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert element == expected_element_class(
        text="Some lovely text",
        coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
        coordinate_system=coordinate_system,
    )


@pytest.mark.parametrize(
    ("element_type", "expected_checked", "control_type"),
    [
        (ElementType.CHECK_BOX_UNCHECKED, False, "checkbox"),
        (ElementType.CHECK_BOX_CHECKED, True, "checkbox"),
        (ElementType.RADIO_BUTTON_UNCHECKED, False, "radio"),
        (ElementType.RADIO_BUTTON_CHECKED, True, "radio"),
        (ElementType.CHECKED, True, "checkbox"),
        (ElementType.UNCHECKED, False, "checkbox"),
    ],
)
def test_normalize_layout_element_checkable(
    element_type: str, expected_checked: bool, control_type
):
    layout_element = LayoutElement.from_coords(
        type=element_type,
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert isinstance(element, CheckBox)
    assert element == CheckBox(
        checked=expected_checked,
        control_type=control_type,
        coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
        coordinate_system=coordinate_system,
    )


def test_normalize_layout_element_enumerated_list():
    layout_element = LayoutElement.from_coords(
        type="List",
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="1. I'm so cool! 2. You're cool too. 3. We're all cool!",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    elements = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert elements == [
        ListItem(
            text="I'm so cool!",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
        ListItem(
            text="You're cool too.",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
        ListItem(
            text="We're all cool!",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
    ]


def test_normalize_layout_element_bulleted_list():
    layout_element = LayoutElement.from_coords(
        type="List",
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="* I'm so cool! * You're cool too. * We're all cool!",
    )
    coordinate_system = PixelSpace(width=10, height=20)
    elements = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert elements == [
        ListItem(
            text="I'm so cool!",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
        ListItem(
            text="You're cool too.",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
        ListItem(
            text="We're all cool!",
            coordinates=((1, 2), (1, 4), (3, 4), (3, 2)),
            coordinate_system=coordinate_system,
        ),
    ]


def test_layout_list_items_do_not_share_metadata():
    """Each split list item must own its metadata so later updates stay local."""
    metadata = ElementMetadata(page_number=1, filename="scan.png")
    items = common.layout_list_to_list_items(
        "• alpha item\n• beta item",
        coordinates=None,
        coordinate_system=None,
        metadata=metadata,
        detection_origin=None,
    )

    assert len(items) == 2
    assert items[0].metadata is not items[1].metadata
    items[0].metadata.filename = "changed.png"
    assert items[1].metadata.filename == "scan.png"
    assert items[0].metadata.page_number == 1
    assert items[1].metadata.page_number == 1


class MockRunOutput:
    def __init__(self, returncode, stdout, stderr):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def initialized_profile(tmp_path):
    """A template profile that already has LibreOffice's `user/` directory, so no setup runs."""
    template = tmp_path / "template"
    (template / "user").mkdir(parents=True)
    (template / "user" / "registrymodifications.xcu").write_text("initialized")
    return template


def test_convert_office_doc_captures_errors(monkeypatch, caplog, initialized_profile):
    from unstructured.partition.common.common import subprocess

    monkeypatch.setattr(common, "_initialized_profile", lambda: initialized_profile)

    def mock_run(*args, **kwargs):
        return MockRunOutput(1, "an error occurred".encode(), "error details".encode())

    monkeypatch.setattr(subprocess, "run", mock_run)
    common.convert_office_doc("no-real.docx", "fake-directory", target_format="docx")
    assert "soffice failed to convert to format docx with code 1" in caplog.text


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_convert_office_doc_survives_non_utf8_soffice_output(
    stream, monkeypatch, caplog, initialized_profile
):
    """A non-UTF-8 console must not abort the call, on either captured stream.

    LibreOffice echoes the input path using the console encoding, which on Windows is the
    locale codepage rather than UTF-8. A document with a multi-byte name -- `文章.doc` here,
    echoed as CP932 -- made the strict decode raise, failing a conversion `soffice` had already
    done. `stderr` goes through the same decode on the failure branch.
    """
    from unstructured.partition.common.common import subprocess

    monkeypatch.setattr(common, "_initialized_profile", lambda: initialized_profile)

    caplog.set_level(logging.INFO, logger="unstructured")
    # -- "convert 文章.doc -> 文章.docx" as a Japanese console would emit it --
    non_utf8 = "convert 文章.doc -> 文章.docx".encode("cp932")
    # -- stdout must stay non-empty in the stderr case or the retry loop spins instead --
    returncode, stdout, stderr = (
        (0, non_utf8, b"") if stream == "stdout" else (1, b"soffice ran", non_utf8)
    )

    def mock_run(*args, **kwargs):
        return MockRunOutput(returncode, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", mock_run)

    common.convert_office_doc("文章.doc", "fake-directory", target_format="docx")

    # -- the ASCII part survives, the undecodable bytes are shown, and the whole record is
    # -- still encodable by a handler using the locale codepage --
    assert "convert" in caplog.text
    assert ".docx" in caplog.text
    assert r"\x95\xb6" in caplog.text
    caplog.text.encode("ascii")


def test_convert_office_docs_use_separate_profiles(monkeypatch, initialized_profile):
    profiles = []
    monkeypatch.setattr(common, "_initialized_profile", lambda: initialized_profile)

    def mock_run(command, *, capture_output):
        profiles.append(next(arg for arg in command if arg.startswith("-env:UserInstallation=")))
        # -- each call must be handed a copy that carries the initialized profile --
        profile_path = pathlib.Path(urllib.parse.urlparse(profiles[-1].split("=", 1)[1]).path)
        assert (profile_path / "user" / "registrymodifications.xcu").read_text() == "initialized"
        return MockRunOutput(0, b"converted", b"")

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    common.convert_office_doc("first.doc", "output")
    common.convert_office_doc("second.doc", "output")

    assert len(set(profiles)) == 2


def _profile_path(command) -> pathlib.Path:
    """The directory passed as `-env:UserInstallation=...` in a `soffice` command."""
    uri = next(arg for arg in command if arg.startswith("-env:UserInstallation="))
    return pathlib.Path(urllib.parse.urlparse(uri.split("=", 1)[1]).path)


def test_convert_office_doc_reuses_an_initialized_profile_across_calls(monkeypatch, tmp_path):
    """LibreOffice's first-start setup is paid once per process, not once per conversion.

    A new profile per call isolated concurrent conversions but made every call start LibreOffice
    cold. The template is initialized once and copied, so the first-start setup does not repeat.
    """
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    monkeypatch.setattr(
        common, "TemporaryDirectory", lambda **kwargs: _make_directory(tmp_path / "tmp", **kwargs)
    )
    commands = []

    def mock_run(command, *, capture_output):
        commands.append(command)
        # -- initializing a fresh profile leaves the `user/` directory behind --
        (_profile_path(command) / "user").mkdir(parents=True, exist_ok=True)
        return MockRunOutput(0, b"converted", b"")

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    common.convert_office_doc("first.doc", "output")
    common.convert_office_doc("second.doc", "output")

    initializations = [
        command
        for command in commands
        if "first.doc" not in command and "second.doc" not in command
    ]
    assert len(initializations) == 1


def test_convert_office_doc_restarts_when_the_profile_initialization_restarts(
    monkeypatch, tmp_path
):
    """Initializing the template itself can request the restart a first profile use triggers."""
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    monkeypatch.setattr(
        common, "TemporaryDirectory", lambda **kwargs: _make_directory(tmp_path / "tmp", **kwargs)
    )
    commands = []
    outputs = iter([MockRunOutput(81, b"", b""), MockRunOutput(0, b"", b"")])

    def mock_run(command, *, capture_output):
        commands.append(command)
        output = next(outputs, MockRunOutput(0, b"converted", b""))
        if output.returncode == 0:
            (_profile_path(command) / "user").mkdir(parents=True, exist_ok=True)
        return output

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    common.convert_office_doc("example.doc", "output", wait_for_soffice_ready_time_out=0)

    initializations = [command for command in commands if "example.doc" not in command]
    assert len(initializations) == 2
    assert initializations[0] == initializations[1]


def _make_directory(root, **kwargs):
    """Return a `TemporaryDirectory` under `root` that stays alive for the whole test."""
    root.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(dir=root, **kwargs)


def test_convert_office_doc_rebuilds_a_missing_template(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    profiles = []

    def mock_run(command, *, capture_output):
        if command[-1].endswith("unstructured-office-profile-init.doc"):
            profile = _profile_path(command)
            profiles.append(profile)
            (profile / "user").mkdir()
            return MockRunOutput(1, b"", b"missing input")
        assert (_profile_path(command) / "user").is_dir()
        return MockRunOutput(0, b"converted", b"")

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    common.convert_office_doc("first.doc", str(tmp_path))
    profiles[0].rename(tmp_path / "old-profile")
    common.convert_office_doc("second.doc", str(tmp_path))

    assert len(profiles) == 2
    assert profiles[0] != profiles[1]


def test_convert_office_doc_preserves_profile_copy_error(monkeypatch, tmp_path):
    missing_profile = tmp_path / "missing-profile"
    monkeypatch.setattr(common, "_initialized_profile", lambda: missing_profile)

    with pytest.raises(FileNotFoundError, match="missing-profile"):
        common.convert_office_doc("example.doc", str(tmp_path))


@pytest.mark.parametrize(("returncode", "creates_profile"), [(1, False), (-15, True)])
def test_convert_office_doc_reports_failed_profile_setup(monkeypatch, returncode, creates_profile):
    monkeypatch.setattr(common, "_initialized_profile_directory", None)

    def mock_run(command, *, capture_output):
        if creates_profile:
            (_profile_path(command) / "user").mkdir()
        return MockRunOutput(returncode, b"", b"setup failed")

    monkeypatch.setattr(common.subprocess, "run", mock_run)

    with pytest.raises(
        RuntimeError, match="could not initialize a LibreOffice profile.*setup failed"
    ):
        common.convert_office_doc("example.doc", "output")

    assert common._initialized_profile_directory is None


def test_interrupted_profile_setup_is_retried_with_a_fresh_directory(monkeypatch):
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    profiles = []

    def mock_run(command, *, capture_output):
        profile = _profile_path(command)
        profiles.append(profile)
        (profile / "user").mkdir()
        assert common._initialized_profile_directory is None
        if len(profiles) == 1:
            raise InterruptedError
        return MockRunOutput(1, b"", b"missing input")

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    with pytest.raises(InterruptedError):
        common._initialized_profile()

    ready = common._initialized_profile()
    assert len(profiles) == 2
    assert profiles[0] != ready.resolve() == profiles[1]


def test_convert_office_doc_reports_missing_soffice(monkeypatch, tmp_path):
    """A missing binary during profile initialization gets the same install instructions."""
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    monkeypatch.setattr(
        common, "TemporaryDirectory", lambda **kwargs: _make_directory(tmp_path / "tmp", **kwargs)
    )

    def mock_run(command, *, capture_output):
        raise FileNotFoundError("soffice")

    monkeypatch.setattr(common.subprocess, "run", mock_run)

    with pytest.raises(FileNotFoundError, match="Please install libreoffice"):
        common.convert_office_doc("example.doc", "output")


def test_convert_office_doc_retries_when_soffice_prints_nothing_then_succeeds(
    monkeypatch, initialized_profile
):
    """On macOS a conversion that has not finished yet exits 0 with no stdout."""
    monkeypatch.setattr(common, "_initialized_profile", lambda: initialized_profile)

    outputs = iter(
        [
            MockRunOutput(0, b"", b""),
            MockRunOutput(0, b"", b""),
            MockRunOutput(0, b"converted", b""),
        ]
    )

    def mock_run(command, *, capture_output):
        return next(outputs)

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    monkeypatch.setattr(common, "sleep", lambda _: None)

    common.convert_office_doc("example.doc", "output", wait_for_soffice_ready_time_out=10)


def test_convert_office_doc_gives_up_when_soffice_never_prints_anything(
    monkeypatch, caplog, initialized_profile
):
    """The retry loop is bounded by `wait_for_soffice_ready_time_out` rather than spinning."""
    monkeypatch.setattr(common, "_initialized_profile", lambda: initialized_profile)
    calls = []
    clock = iter([0.0, 0.0, 0.5, 2.0, 3.0, 4.0])

    def mock_run(command, *, capture_output):
        calls.append(command)
        return MockRunOutput(0, b"", b"")

    monkeypatch.setattr(common.subprocess, "run", mock_run)
    monkeypatch.setattr(common, "monotonic", lambda: next(clock))
    monkeypatch.setattr(common, "sleep", lambda _: None)

    common.convert_office_doc("example.doc", "output", wait_for_soffice_ready_time_out=1)

    # -- the first run, then retries only while the clock is still short of the deadline --
    assert len(calls) == 3
    assert "soffice failed to convert to format docx with code 0" in caplog.text


def test_convert_office_docs_can_run_concurrently_without_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "_initialized_profile_directory", None)
    conversions = [("simple.doc", "docx"), ("fake-power-point.ppt", "pptx")]
    start = Barrier(len(conversions))

    def convert(conversion):
        filename, target_format = conversion
        output_directory = tmp_path / target_format
        output_directory.mkdir()
        start.wait(timeout=10)
        common.convert_office_doc(
            example_doc_path(filename),
            str(output_directory),
            target_format=target_format,
            wait_for_soffice_ready_time_out=0,
        )
        return output_directory / pathlib.Path(filename).with_suffix(f".{target_format}")

    with ThreadPoolExecutor(max_workers=len(conversions)) as pool:
        converted_files = list(pool.map(convert, conversions))

    assert all(path.is_file() for path in converted_files)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<table><tbody><tr><td>👨\\U+1F3FB🔧</td></tr></tbody></table>", True),
        ("<table><tbody><tr><td>Hello!</td></tr></tbody></table>", False),
    ],
)
def test_contains_emoji(text, expected):
    assert common.contains_emoji(text) is expected


def test_get_page_image_metadata_and_coordinate_system():
    doc = MockDocumentLayout()
    metadata = common.get_page_image_metadata(doc.pages[0])
    assert isinstance(metadata, dict)


def test_ocr_data_to_elements_expands_an_inferred_list_element_into_one_element_per_item():
    """An inferred ``List`` yields one ``ListItem`` per item, each carrying the common metadata."""
    box = ((0, 0), (30, 0), (30, 12), (0, 12))
    ocr_data = [
        {"type": "List", "text": "1. foo\n2. bar", "coordinates": box},
        {"type": "Title", "text": "a title", "coordinates": box},
    ]

    elements = common.ocr_data_to_elements(
        ocr_data=ocr_data,
        image_size=(100, 100),
        common_metadata=ElementMetadata(filetype="png"),
    )

    assert [(element.category, element.text) for element in elements] == [
        (ElementType.LIST_ITEM, "foo"),
        (ElementType.LIST_ITEM, "bar"),
        (ElementType.TITLE, "a title"),
    ]
    assert all(element.metadata.filetype == "png" for element in elements)


def test_ocr_data_to_elements():
    filename = example_doc_path("img/layout-parser-paper-fast.jpg")
    text_regions = [
        TextRegion.from_coords(
            163.0,
            115.0,
            452.0,
            129.0,
            text="LayoutParser: A Unified Toolkit for Deep",
        ),
        TextRegion.from_coords(
            156.0,
            132.0,
            457.0,
            147.0,
            text="Learning Based Document Image Analysis",
        ),
    ]
    ocr_data = [
        LayoutElement(
            bbox=r.bbox,
            text=r.text,
            source=r.source,
            type=ElementType.UNCATEGORIZED_TEXT,
        )
        for r in text_regions
    ]
    image = Image.open(filename)

    elements = common.ocr_data_to_elements(
        ocr_data=ocr_data,
        image_size=image.size,
    )

    assert len(ocr_data) == len(elements)
    assert {el.category for el in elements} == {ElementType.UNCATEGORIZED_TEXT}

    # check coordinates metadata
    image_width, image_height = image.size
    coordinate_system = PixelSpace(width=image_width, height=image_height)
    for el, layout_el in zip(elements, ocr_data):
        assert el.metadata.coordinates == CoordinatesMetadata(
            points=layout_el.bbox.coordinates,
            system=coordinate_system,
        )


def test_normalize_layout_element_layout_element_text_source_metadata():
    layout_element = LayoutElement.from_coords(
        type="NarrativeText",
        x1=1,
        y1=2,
        x2=3,
        y2=4,
        text="Some lovely text",
        is_extracted=IsExtracted.TRUE,
    )
    coordinate_system = PixelSpace(width=10, height=20)
    element = common.normalize_layout_element(
        layout_element,
        coordinate_system=coordinate_system,
    )
    assert hasattr(element, "metadata")
    assert hasattr(element.metadata, "is_extracted")
    assert element.metadata.is_extracted == "true"
