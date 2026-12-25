# pyright: reportPrivateUsage=false

"""Tests for partition_audio (speech-to-text in multimodal pipeline)."""

from __future__ import annotations

import io
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Generator
from unittest.mock import MagicMock, patch

import pytest

from unstructured.documents.elements import NarrativeText
from unstructured.file_utils.model import FileType
from unstructured.partition.audio import partition_audio
from unstructured.partition.auto import partition

# ================================================================================================
# Shared fixtures
# ================================================================================================

_ONE_SEGMENT = [{"text": "Hello, world.", "start": 0.0, "end": 1.0}]


@contextmanager
def _tmp_audio(suffix: str = ".wav", content: bytes = b"\x00" * 44) -> Generator[str, None, None]:
    """Yield the path to a temporary audio file, deleting it on exit."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(content)
        tmp.flush()
        path = tmp.name
    try:
        yield path
    finally:
        Path(path).unlink(missing_ok=True)


@pytest.fixture
def mock_stt_agent() -> Generator[MagicMock, None, None]:
    """Patch SpeechToTextAgent.get_agent and yield the mock agent instance.

    Tests that only need a working agent (and don't care about call details) can use
    this fixture directly. Tests that need to inspect mock calls should use
    ``@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")`` directly so
    the mock is visible in the function signature.
    """
    with patch("unstructured.partition.audio.SpeechToTextAgent.get_agent") as mock_get_agent:
        agent = mock_get_agent.return_value
        agent.transcribe_segments.return_value = _ONE_SEGMENT
        yield agent


@pytest.fixture
def _clear_stt_cache() -> Generator[None, None, None]:
    """Clear SpeechToTextAgent.get_instance lru_cache before and after the test.

    Use in any test that touches get_instance or get_agent directly so cached state
    does not leak between tests (mirrors OCRAgent _clear_cache in test_ocr_interface).
    Tests that patch get_instance (e.g. get_agent tests using mock_get_instance) never
    call the real get_instance, so the cache is unchanged by them and this fixture is
    a no-op for those; it matters for tests that call get_instance directly.
    """
    from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
        SpeechToTextAgent,
    )

    SpeechToTextAgent.get_instance.cache_clear()
    yield
    SpeechToTextAgent.get_instance.cache_clear()


# ================================================================================================
# Input validation
# ================================================================================================


def test_partition_audio_raises_with_neither_filename_nor_file():
    with pytest.raises(ValueError, match="Exactly one of .* must be specified"):
        partition_audio()


def test_partition_audio_raises_with_both_filename_and_file():
    with _tmp_audio() as path:
        with pytest.raises(ValueError, match="Exactly one of .* must be specified"):
            with open(path, "rb") as f:
                partition_audio(filename=path, file=f)


# ================================================================================================
# Core element output
# ================================================================================================


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_from_filename_returns_transcript_elements(mock_get_agent):
    mock_agent = mock_get_agent.return_value
    mock_agent.transcribe_segments.return_value = [
        {"text": "Hello, this is a test transcript.", "start": 0.0, "end": 2.5},
    ]

    with _tmp_audio() as path:
        elements = partition_audio(filename=path)

    assert len(elements) == 1
    assert isinstance(elements[0], NarrativeText)
    assert elements[0].text == "Hello, this is a test transcript."
    assert elements[0].metadata.detection_origin == "speech_to_text"
    assert elements[0].metadata.segment_start_seconds == 0.0
    assert elements[0].metadata.segment_end_seconds == 2.5
    mock_get_agent.assert_called_once_with(None)
    mock_agent.transcribe_segments.assert_called_once_with(path, language=None)


def test_partition_audio_empty_transcript_returns_empty_list(mock_stt_agent):
    mock_stt_agent.transcribe_segments.return_value = []
    with _tmp_audio() as path:
        assert partition_audio(filename=path) == []


def test_partition_audio_returns_one_element_per_segment(mock_stt_agent):
    mock_stt_agent.transcribe_segments.return_value = [
        {"text": "First segment.", "start": 0.0, "end": 1.0},
        {"text": "Second segment.", "start": 1.0, "end": 2.5},
        {"text": "Third segment.", "start": 2.5, "end": 4.0},
    ]

    with _tmp_audio() as path:
        elements = partition_audio(filename=path)

    assert len(elements) == 3
    assert elements[0].text == "First segment."
    assert elements[0].metadata.segment_start_seconds == 0.0
    assert elements[0].metadata.segment_end_seconds == 1.0
    assert elements[1].text == "Second segment."
    assert elements[1].metadata.segment_start_seconds == 1.0
    assert elements[1].metadata.segment_end_seconds == 2.5
    assert elements[2].text == "Third segment."
    assert elements[2].metadata.segment_start_seconds == 2.5
    assert elements[2].metadata.segment_end_seconds == 4.0


def test_partition_audio_filters_whitespace_only_segments(mock_stt_agent):
    mock_stt_agent.transcribe_segments.return_value = [
        {"text": "  ", "start": 0.0, "end": 0.5},
        {"text": "Real content.", "start": 0.5, "end": 2.0},
        {"text": "\t\n", "start": 2.0, "end": 2.5},
    ]

    with _tmp_audio() as path:
        elements = partition_audio(filename=path)

    assert len(elements) == 1
    assert elements[0].text == "Real content."


# ================================================================================================
# Temp-file lifecycle (file-object input)
# ================================================================================================


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_from_file_uses_temp_path_and_cleans_up(mock_get_agent):
    mock_agent = mock_get_agent.return_value
    mock_agent.transcribe_segments.return_value = [
        {"text": "From file object.", "start": 0.0, "end": 1.0},
    ]

    captured_temp_path: list[str] = []
    real_named_temp = tempfile.NamedTemporaryFile

    def spy_named_temp(*args, **kwargs):
        ctx = real_named_temp(*args, **kwargs)
        captured_temp_path.append(ctx.name)
        return ctx

    with _tmp_audio() as path:
        with open(path, "rb") as f:
            with patch("unstructured.partition.audio.tempfile.NamedTemporaryFile", spy_named_temp):
                elements = partition_audio(file=f, metadata_filename="recording.wav")

    assert len(elements) == 1
    assert elements[0].text == "From file object."
    assert elements[0].metadata.filename == "recording.wav"
    assert len(captured_temp_path) == 1, "expected exactly one temp file to be created"
    assert not Path(captured_temp_path[0]).exists(), "temp file was not deleted after partitioning"


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_from_non_seekable_file(mock_get_agent):
    """A pipe or streamed HTTP body cannot be rewound; all its bytes still reach the STT agent."""
    import os
    import threading

    payload = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 28
    transcribed: list[bytes] = []

    def transcribe(audio_path, language=None):
        transcribed.append(Path(audio_path).read_bytes())
        return _ONE_SEGMENT

    mock_get_agent.return_value.transcribe_segments.side_effect = transcribe

    read_fd, write_fd = os.pipe()

    def write_payload():
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(payload)

    writer_thread = threading.Thread(target=write_payload)
    writer_thread.start()
    with os.fdopen(read_fd, "rb") as pipe:
        assert not pipe.seekable()
        elements = partition_audio(file=pipe)
    writer_thread.join()

    assert [e.text for e in elements] == ["Hello, world."]
    assert transcribed == [payload]
    assert elements[0].metadata.filetype == "audio/wav"


class _NonSeekableStream:
    """Minimal non-seekable binary stream that replays scripted `read()` results.

    Each item is returned by one `read()` call: `bytes` as-is, `None` for a would-block read, or an
    exception instance to raise. After the script is exhausted, reads return `b""` (EOF).
    """

    def __init__(self, script: list, name: object = None):
        self._script = list(script)
        self.read_sizes: list[int] = []
        self.closed = False
        if name is not None:
            self.name = name

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1):
        self.read_sizes.append(size)
        if not self._script:
            return b""
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def isolated_tempdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Route `tempfile` to an empty directory so a test can assert nothing is left behind."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_partition_audio_from_streaming_tar(mock_stt_agent, isolated_tempdir):
    """A streaming tar member can be read even when it cannot report seekability."""
    archive = io.BytesIO()
    payload = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 28
    with tarfile.open(fileobj=archive, mode="w") as writer:
        info = tarfile.TarInfo("clip.wav")
        info.size = len(payload)
        writer.addfile(info, io.BytesIO(payload))

    def transcribe(audio_path, language=None):
        assert Path(audio_path).read_bytes() == payload
        return _ONE_SEGMENT

    mock_stt_agent.transcribe_segments.side_effect = transcribe
    archive.seek(0)
    with tarfile.open(fileobj=archive, mode="r|*") as reader:
        member = reader.extractfile(next(iter(reader)))
        assert member is not None
        with member:
            elements = partition_audio(file=member)

    assert elements[0].text == "Hello, world."
    assert list(isolated_tempdir.iterdir()) == []


@patch("unstructured.partition.audio._COPY_CHUNK_SIZE", 64)
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_streams_large_non_seekable_file_in_bounded_chunks(mock_get_agent):
    """A recording larger than one chunk is copied to disk chunk by chunk, byte for byte."""
    header = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 28
    payload = header + bytes(range(256)) * 3
    chunks = [payload[i : i + 64] for i in range(0, len(payload), 64)]
    stream = _NonSeekableStream(chunks)
    transcribed: list[bytes] = []

    def transcribe(audio_path, language=None):
        transcribed.append(Path(audio_path).read_bytes())
        return _ONE_SEGMENT

    mock_get_agent.return_value.transcribe_segments.side_effect = transcribe

    elements = partition_audio(file=stream)

    assert len(chunks) > 1
    assert transcribed == [payload]
    assert max(stream.read_sizes) == 64
    assert elements[0].metadata.filetype == "audio/wav"


@pytest.mark.parametrize("would_block", [None, BlockingIOError(11, "would block")])
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_rejects_non_blocking_stream_with_no_data_yet(
    mock_get_agent, would_block, isolated_tempdir: Path
):
    """A would-block read is not EOF: a partial recording must never reach transcription."""
    stream = _NonSeekableStream([b"RIFF", would_block, b"more audio"])

    with pytest.raises(ValueError, match="non-blocking stream"):
        partition_audio(file=stream)

    mock_get_agent.return_value.transcribe_segments.assert_not_called()
    assert list(isolated_tempdir.iterdir()) == []
    assert not stream.closed


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_cleans_up_when_non_seekable_read_fails(
    mock_get_agent, isolated_tempdir: Path
):
    stream = _NonSeekableStream([b"RIFF", OSError("connection reset")])

    with pytest.raises(OSError, match="connection reset"):
        partition_audio(file=stream)

    mock_get_agent.return_value.transcribe_segments.assert_not_called()
    assert list(isolated_tempdir.iterdir()) == []
    assert not stream.closed


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_cleans_up_when_non_seekable_detection_fails(
    mock_get_agent, isolated_tempdir: Path
):
    stream = _NonSeekableStream([b"\x00" * 16])
    detect_failure = RuntimeError("detect failed")

    with (
        patch("unstructured.partition.audio.detect_filetype", side_effect=detect_failure),
        pytest.raises(RuntimeError, match="detect failed"),
    ):
        partition_audio(file=stream)

    mock_get_agent.return_value.transcribe_segments.assert_not_called()
    assert list(isolated_tempdir.iterdir()) == []
    assert not stream.closed


class _TempFileFailingOnClose:
    """Wraps a real temporary file whose `close()` (the final flush) raises after closing it."""

    def __init__(self, real: IO[bytes], write_error: BaseException | None):
        self._real = real
        self._write_error = write_error
        self.name = real.name

    def write(self, data: bytes) -> int:
        if self._write_error is not None:
            raise self._write_error
        return self._real.write(data)

    def close(self) -> None:
        self._real.close()
        raise OSError("flush failed")

    def __enter__(self) -> _TempFileFailingOnClose:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


@pytest.mark.parametrize(
    ("write_error", "expected_error"),
    [(None, "flush failed"), (OSError("disk full"), "disk full")],
    ids=["final-close-fails", "write-and-close-fail"],
)
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_cleans_up_when_temp_file_close_fails(
    mock_get_agent, write_error, expected_error, isolated_tempdir: Path
):
    """A failing flush/close never leaves the staged recording on disk, and the first error wins."""
    real_named_temp = tempfile.NamedTemporaryFile

    def named_temp_failing_on_close(*args, **kwargs):
        return _TempFileFailingOnClose(real_named_temp(*args, **kwargs), write_error)

    stream = _NonSeekableStream([b"RIFF", b"more audio"])

    with (
        patch(
            "unstructured.partition.audio.tempfile.NamedTemporaryFile",
            named_temp_failing_on_close,
        ),
        pytest.raises(OSError, match=expected_error),
    ):
        partition_audio(file=stream)

    mock_get_agent.return_value.transcribe_segments.assert_not_called()
    assert list(isolated_tempdir.iterdir()) == []
    assert not stream.closed


@pytest.mark.parametrize("name", ["clip.mp3", Path("clip.mp3")])
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_keeps_name_of_non_seekable_file(mock_get_agent, name):
    """The stream's own name still drives the temp-file suffix and the extension fallback."""
    stream = _NonSeekableStream([b"\x00" * 64], name=name)
    stt_paths: list[str] = []

    def transcribe(audio_path, language=None):
        stt_paths.append(audio_path)
        return _ONE_SEGMENT

    mock_get_agent.return_value.transcribe_segments.side_effect = transcribe

    elements = partition_audio(file=stream)

    assert Path(stt_paths[0]).suffix == ".mp3"
    assert elements[0].metadata.filetype == "audio/mpeg"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (b"fLaC", "audio/flac"),
        (b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x1e\x01vorbis", "audio/ogg"),
    ],
)
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_detects_type_of_non_seekable_file_from_its_content(
    mock_get_agent, header, expected
):
    """With no name to go by, the type comes from the copied bytes, not from the WAV fallback."""
    stream = _NonSeekableStream([header + b"\x00" * 60])
    mock_get_agent.return_value.transcribe_segments.return_value = _ONE_SEGMENT

    elements = partition_audio(file=stream)

    assert elements[0].metadata.filetype == expected


class _ClipPathLike:
    """`PathLike` whose `str()` is its repr, like `os.DirEntry`."""

    def __fspath__(self) -> str:
        return "clip.mp3"


@pytest.mark.parametrize("seekable", [True, False])
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("clip.mp3", "audio/mpeg"),  # -- stream name wins over `metadata_filename` --
        (Path("clip.mp3"), "audio/mpeg"),
        (_ClipPathLike(), "audio/mpeg"),
        ("clip", "audio/flac"),  # -- no extension on the stream name, so `metadata_filename` --
        (7, "audio/flac"),  # -- a file descriptor, as `os.fdopen()` streams have --
    ],
)
@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_uses_same_mime_type_hint_for_seekable_and_non_seekable_files(
    mock_get_agent, name, expected, seekable
):
    """Undetectable content falls back to the same filename extension for both kinds of stream."""
    payload = b"\x00\x01\x02\x03" * 16
    stream = io.BytesIO(payload) if seekable else _NonSeekableStream([payload])
    stream.name = name
    mock_get_agent.return_value.transcribe_segments.return_value = _ONE_SEGMENT

    elements = partition_audio(file=stream, metadata_filename="recording.flac")

    assert elements[0].metadata.filetype == expected


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_cleans_up_temp_file_when_transcription_raises(mock_get_agent):
    mock_agent = mock_get_agent.return_value
    mock_agent.transcribe_segments.side_effect = RuntimeError("transcription failed")

    captured_temp_path: list[str] = []
    real_named_temp = tempfile.NamedTemporaryFile

    def spy_named_temp(*args, **kwargs):
        ctx = real_named_temp(*args, **kwargs)
        captured_temp_path.append(ctx.name)
        return ctx

    with _tmp_audio() as path:
        with open(path, "rb") as f:
            with patch("unstructured.partition.audio.tempfile.NamedTemporaryFile", spy_named_temp):
                with pytest.raises(RuntimeError, match="transcription failed"):
                    partition_audio(file=f)

    assert len(captured_temp_path) == 1, "expected exactly one temp file to be created"
    assert not Path(captured_temp_path[0]).exists(), "temp file was not deleted after exception"


# ================================================================================================
# MIME type / filetype metadata
# ================================================================================================


@pytest.mark.parametrize("content_type", ["Audio/WebM", "audio/webm;codecs=opus"])
def test_partition_audio_upload_with_content_type(content_type, mock_stt_agent):
    """The supplied media type selects the audio partitioner and labels its output."""
    segments = partition(file=io.BytesIO(bytes(44)), content_type=content_type)

    assert [segment.metadata.filetype for segment in segments] == ["audio/webm"]
    mock_stt_agent.transcribe_segments.assert_called_once()


@pytest.mark.parametrize("content_type", ["audio/webm", "audio/webm;codecs=opus"])
def test_partition_empty_audio_upload_skips_transcription(content_type, mock_stt_agent):
    assert partition(file=io.BytesIO(b""), content_type=content_type) == []
    mock_stt_agent.transcribe_segments.assert_not_called()


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
@patch("unstructured.partition.audio.detect_filetype")
def test_partition_audio_stamps_correct_mime_type_for_detected_format(mock_detect, mock_get_agent):
    """metadata.filetype reflects the actual detected audio format, not a hardcoded WAV."""
    mock_detect.return_value = FileType.MP3
    mock_get_agent.return_value.transcribe_segments.return_value = [
        {"text": "MP3 content.", "start": 0.0, "end": 1.0},
    ]

    with _tmp_audio(suffix=".mp3", content=b"\xff\xfb" + b"\x00" * 42) as path:
        elements = partition_audio(filename=path)

    assert len(elements) == 1
    assert elements[0].metadata.filetype == FileType.MP3.mime_type  # "audio/mpeg"


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
@patch("unstructured.partition.audio.detect_filetype")
def test_partition_audio_falls_back_to_wav_mime_type_when_format_undetectable(
    mock_detect, mock_get_agent
):
    """When filetype detection returns UNK, metadata.filetype falls back to audio/wav."""
    mock_detect.return_value = FileType.UNK
    mock_get_agent.return_value.transcribe_segments.return_value = [
        {"text": "Unknown format.", "start": 0.0, "end": 1.0},
    ]

    with _tmp_audio() as path:
        elements = partition_audio(filename=path)

    assert len(elements) == 1
    assert elements[0].metadata.filetype == FileType.WAV.mime_type  # "audio/wav"


# ================================================================================================
# FileType model
# ================================================================================================


@pytest.mark.parametrize(
    "file_type",
    [
        FileType.FLAC,
        FileType.M4A,
        FileType.MP3,
        FileType.OGG,
        FileType.OPUS,
        FileType.WAV,
        FileType.WEBM,
    ],
)
def test_audio_file_types_are_partitionable(file_type: FileType):
    assert file_type.is_partitionable
    assert file_type.partitioner_shortname == "audio"
    assert file_type.partitioner_function_name == "partition_audio"
    assert file_type.extra_name == "audio"
    # STT agent deps are validated at runtime by the chosen agent, not at FileType level
    assert file_type.importable_package_dependencies == ()


# ================================================================================================
# _audio_suffix helper
# ================================================================================================


@pytest.mark.parametrize(
    ("metadata_filename", "file_name", "expected"),
    [
        ("recording.mp3", None, ".mp3"),
        ("recording.mp3", "other.wav", ".mp3"),  # metadata_filename wins
        (None, "audio.flac", ".flac"),
        (None, None, ".wav"),  # fallback
        ("noext", None, ".wav"),  # no extension → fallback
        (None, 3, ".wav"),  # `os.fdopen()` file: name is an int descriptor
        (None, Path("clip.ogg"), ".ogg"),  # `PathLike` name
    ],
)
def test_audio_suffix(metadata_filename, file_name, expected):
    from io import BytesIO

    from unstructured.partition.audio import _audio_suffix

    f: IO[bytes] = BytesIO(b"")
    if file_name is not None:
        f.name = file_name  # type: ignore[attr-defined]
    assert _audio_suffix(f, metadata_filename) == expected


# ================================================================================================
# partition_audio parameter forwarding
# ================================================================================================


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_forwards_custom_stt_agent_to_get_agent(mock_get_agent):
    mock_get_agent.return_value.transcribe_segments.return_value = _ONE_SEGMENT
    custom_module = (
        "unstructured.partition.utils.speech_to_text.whisper_stt.SpeechToTextAgentWhisper"
    )

    with _tmp_audio() as path:
        partition_audio(filename=path, stt_agent=custom_module)

    mock_get_agent.assert_called_once_with(custom_module)


@patch("unstructured.partition.audio.SpeechToTextAgent.get_agent")
def test_partition_audio_forwards_language_to_transcribe_segments(mock_get_agent):
    mock_agent = mock_get_agent.return_value
    mock_agent.transcribe_segments.return_value = [
        {"text": "Hola mundo.", "start": 0.0, "end": 1.5},
    ]

    with _tmp_audio() as path:
        elements = partition_audio(filename=path, language="es")

    mock_agent.transcribe_segments.assert_called_once_with(path, language="es")
    assert elements[0].text == "Hola mundo."


# ================================================================================================
# SpeechToTextAgent unit tests
# ================================================================================================


@pytest.mark.usefixtures("_clear_stt_cache")
class TestSpeechToTextAgentInterface:
    """Unit tests for the SpeechToTextAgent base class."""

    def test_get_agent_uses_env_config_when_no_module_given(self):
        import os
        from unittest.mock import patch as _patch

        from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
            SpeechToTextAgent,
        )

        sentinel = "unstructured.partition.utils.speech_to_text.whisper_stt.SentinelAgent"
        with (
            _patch.dict(os.environ, {"STT_AGENT": sentinel}),
            _patch.object(SpeechToTextAgent, "get_instance") as mock_get_instance,
        ):
            SpeechToTextAgent.get_agent(None)
            mock_get_instance.assert_called_once_with(sentinel)

    def test_get_agent_passes_explicit_module_to_get_instance(self):
        from unittest.mock import patch as _patch

        from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
            SpeechToTextAgent,
        )

        custom = "unstructured.partition.utils.speech_to_text.whisper_stt.SpeechToTextAgentWhisper"
        with _patch.object(SpeechToTextAgent, "get_instance") as mock_get_instance:
            SpeechToTextAgent.get_agent(custom)
            mock_get_instance.assert_called_once_with(custom)

    def test_get_instance_rejects_non_whitelisted_module(self):
        from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
            SpeechToTextAgent,
        )

        with pytest.raises(ValueError, match="must be in the whitelist"):
            SpeechToTextAgent.get_instance("evil.module.EvilAgent")

    def test_get_instance_rejects_whitelisted_module_attribute_that_is_not_a_class(self):
        """Whitelisted module exposes a non-class (e.g. function or constant) -> TypeError."""
        from unittest.mock import MagicMock, patch

        from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
            SpeechToTextAgent,
        )

        agent_module = "unstructured.partition.utils.speech_to_text.whisper_stt.some_function"
        mock_mod = MagicMock()
        mock_mod.some_function = lambda x: x  # not a class

        with patch(
            "unstructured.partition.utils.speech_to_text.speech_to_text_interface.importlib.import_module",
            return_value=mock_mod,
        ):
            with pytest.raises(TypeError, match="does not refer to a class"):
                SpeechToTextAgent.get_instance(agent_module)

    def test_get_instance_rejects_class_that_does_not_subclass_speech_to_text_agent(self):
        """Whitelisted module exposes a class not subclassing SpeechToTextAgent -> TypeError."""
        from unittest.mock import MagicMock, patch

        from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
            SpeechToTextAgent,
        )

        agent_module = "unstructured.partition.utils.speech_to_text.whisper_stt.WrongClass"
        mock_mod = MagicMock()
        mock_mod.WrongClass = object  # a class, but not a subclass of SpeechToTextAgent

        with patch(
            "unstructured.partition.utils.speech_to_text.speech_to_text_interface.importlib.import_module",
            return_value=mock_mod,
        ):
            with pytest.raises(TypeError, match="must be a subclass of SpeechToTextAgent"):
                SpeechToTextAgent.get_instance(agent_module)
