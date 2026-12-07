"""`partition()` accepts readable pipes without seeking or closing them."""

import io
import json
import os
import tempfile
from unittest.mock import patch

import pytest

from unstructured.documents.elements import Title
from unstructured.partition import auto
from unstructured.partition.auto import partition

TEXT = "Hello world. This is a plain text document."

# A minimal 44-byte RIFF/WAVE header with an empty data chunk.
_WAV_BYTES = (
    b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
)

# Non-WAV bytes (an ID3 header plus padding) longer than the 16-byte test spool threshold.
_MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 16


def _pipe_with_text():
    """Return the read end of a real OS pipe that holds TEXT plus a newline."""
    reader_fd, writer_fd = os.pipe()
    with os.fdopen(writer_fd, "wb") as writer:
        writer.write(TEXT.encode() + b"\n")
    return os.fdopen(reader_fd, "rb")


def test_partition_from_a_real_pipe_with_content_type():
    """partition() reads a whole pipe when content_type is given and leaves it open."""
    with _pipe_with_text() as reader:
        assert not reader.seekable()
        elements = partition(file=reader, content_type="text/plain")
        assert reader.read() == b""
        assert not reader.closed
    assert " ".join(e.text for e in elements) == TEXT


def test_partition_from_a_real_pipe_detects_type_from_metadata_filename():
    """partition() detects a pipe's type from metadata_filename without losing leading bytes."""
    with _pipe_with_text() as reader:
        assert not reader.seekable()
        elements = partition(file=reader, metadata_filename="note.txt")
        assert reader.read() == b""
        assert not reader.closed
    assert " ".join(e.text for e in elements) == TEXT
    assert elements[0].metadata.filetype == "text/plain"


def test_seekable_input_is_passed_through_unchanged(monkeypatch):
    """A seekable file is partitioned in place, not copied into a new buffer."""
    stream = io.BytesIO(TEXT.encode())
    seen = []
    real_detect = auto.detect_filetype

    def spy(*args, **kwargs):
        """Record the file handed to detect_filetype(), then call the real function."""
        seen.append(kwargs["file"])
        return real_detect(*args, **kwargs)

    monkeypatch.setattr(auto, "detect_filetype", spy)
    elements = partition(file=stream, content_type="text/plain")
    assert len(seen) == 1
    assert seen[0] is stream
    assert " ".join(e.text for e in elements) == TEXT


def test_partition_rejects_a_nonblocking_pipe_that_would_block():
    """A non-blocking pipe with no more data raises instead of partitioning a partial read."""
    reader_fd, writer_fd = os.pipe()
    writer = os.fdopen(writer_fd, "wb")
    try:
        writer.write(b"Title.\n\nFirst paragraph.\n")
        writer.flush()
        os.set_blocking(reader_fd, False)
        with os.fdopen(reader_fd, "rb") as reader:
            with pytest.raises(BlockingIOError):
                partition(file=reader, content_type="text/plain")
            assert not reader.closed
    finally:
        writer.close()


class _FailingRaw(io.RawIOBase):
    """A non-seekable raw stream that yields a short prefix, then fails."""

    def __init__(self):
        """Start with the prefix still unread."""
        self._sent = False

    def readable(self):
        """Report the stream as readable."""
        return True

    def readinto(self, buffer):
        """Deliver the prefix once, then raise a connection error."""
        if self._sent:
            raise OSError("connection reset")
        self._sent = True
        data = b"Hello "
        buffer[: len(data)] = data
        return len(data)


def test_partition_propagates_a_read_error_after_partial_input(monkeypatch):
    """A read error after partial input propagates and the spool is closed."""
    spools = []

    class RecordingSpool(tempfile.SpooledTemporaryFile):
        """Spool that records every instance created."""

        def __init__(self, *args, **kwargs):
            """Create the spool and remember it."""
            super().__init__(*args, **kwargs)
            spools.append(self)

    monkeypatch.setattr(auto.tempfile, "SpooledTemporaryFile", RecordingSpool)
    stream = io.BufferedReader(_FailingRaw())
    with pytest.raises(OSError, match="connection reset"):
        partition(file=stream, content_type="text/plain")
    assert len(spools) == 1
    assert spools[0].closed
    assert not stream.closed


def test_partition_spools_a_large_pipe_to_disk_and_closes_it(monkeypatch):
    """Input larger than the memory threshold rolls over to disk intact and is closed after."""
    monkeypatch.setattr(auto, "_SPOOL_MAX_MEMORY_BYTES", 16)
    seen = []
    real_detect = auto.detect_filetype

    def spy(*args, **kwargs):
        """Record the spool's rollover state and content, then call the real function."""
        spool = kwargs["file"]
        spool.seek(0)
        seen.append((spool, spool._rolled, spool.read()))
        spool.seek(0)
        return real_detect(*args, **kwargs)

    monkeypatch.setattr(auto, "detect_filetype", spy)
    with _pipe_with_text() as reader:
        elements = partition(file=reader, content_type="text/plain")
        assert not reader.closed
    assert len(seen) == 1
    spool, rolled, content = seen[0]
    assert isinstance(spool, tempfile.SpooledTemporaryFile)
    assert rolled
    assert content == TEXT.encode() + b"\n"
    assert spool.closed
    assert " ".join(e.text for e in elements) == TEXT


def test_partition_closes_the_spool_when_partitioning_fails(monkeypatch):
    """The spool is closed and the caller's stream stays open when partitioning raises."""
    seen = []

    def failing_detect(*args, **kwargs):
        """Record the file handed over, then fail."""
        seen.append(kwargs["file"])
        raise RuntimeError("boom")

    monkeypatch.setattr(auto, "detect_filetype", failing_detect)
    with _pipe_with_text() as reader:
        with pytest.raises(RuntimeError, match="boom"):
            partition(file=reader, content_type="text/plain")
        assert not reader.closed
    assert len(seen) == 1
    assert seen[0].closed


class _NonSeekableBytesIO(io.BytesIO):
    """A BytesIO that reports itself as non-seekable."""

    def seekable(self):
        """Report the stream as non-seekable."""
        return False


class _ReadCountingNonSeekable(_NonSeekableBytesIO):
    """A non-seekable BytesIO that counts `read` calls."""

    def __init__(self, *args, **kwargs):
        """Start with no reads recorded."""
        super().__init__(*args, **kwargs)
        self.reads = 0

    def read(self, *args, **kwargs):
        """Count the call, then read."""
        self.reads += 1
        return super().read(*args, **kwargs)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda f: partition("doc.txt", file=f), id="positional-filename"),
        pytest.param(lambda f: partition(filename="doc.txt", file=f), id="keyword-filename"),
        pytest.param(lambda f: partition(file=f, url="https://example.com/doc.txt"), id="url"),
    ],
)
def test_partition_checks_sources_before_reading_a_nonseekable_stream(call):
    """Conflicting input sources raise before the non-seekable stream is read or closed."""
    stream = _ReadCountingNonSeekable(b"Hello world.\n")
    with pytest.raises(ValueError, match="Exactly one of"):
        call(stream)
    assert stream.reads == 0
    assert not stream.closed


@pytest.mark.parametrize("content_type", [None, "application/json"])
def test_named_nonseekable_stream_partitions_like_named_seekable(content_type):
    """A named non-seekable stream keeps its extension hint and matches the seekable output."""
    payload = json.dumps(Title("A title").to_dict()).encode() + b"\n"
    seekable = io.BytesIO(payload)
    seekable.name = "record.ndjson"
    nonseekable = _NonSeekableBytesIO(payload)
    nonseekable.name = "record.ndjson"

    expected = partition(file=seekable, content_type=content_type)
    actual = partition(file=nonseekable, content_type=content_type)

    assert [e.to_dict() for e in actual] == [e.to_dict() for e in expected]
    assert actual[0].category == "Title"
    assert actual[0].metadata.filename is None


def test_partition_transcribes_a_rolled_audio_spool_from_a_wav_temp_file(monkeypatch):
    """A nameless audio pipe that rolls to disk is transcribed from a `.wav` temp file."""
    monkeypatch.setattr(auto, "_SPOOL_MAX_MEMORY_BYTES", 16)
    spools = []

    class RecordingSpool(tempfile.SpooledTemporaryFile):
        """Spool that records every instance created."""

        def __init__(self, *args, **kwargs):
            """Create the spool and remember it."""
            super().__init__(*args, **kwargs)
            spools.append(self)

    monkeypatch.setattr(auto.tempfile, "SpooledTemporaryFile", RecordingSpool)
    calls = []

    def fake_transcribe(path, language=None):
        """Record the temp file path and its bytes while it still exists."""
        with open(path, "rb") as f:
            calls.append((path, f.read()))
        return [{"text": "Hello from a pipe.", "start": 0.0, "end": 1.0}]

    stream = _NonSeekableBytesIO(_WAV_BYTES)
    with patch("unstructured.partition.audio.SpeechToTextAgent.get_agent") as get_agent:
        get_agent.return_value.transcribe_segments.side_effect = fake_transcribe
        elements = partition(file=stream, content_type="audio/wav", metadata_filename="recording")

    assert len(spools) == 1
    assert spools[0]._rolled
    assert spools[0].closed
    assert not stream.closed
    assert len(calls) == 1
    path, data = calls[0]
    assert os.path.splitext(path)[1] == ".wav"
    assert data == _WAV_BYTES
    assert not os.path.exists(path)
    assert [e.text for e in elements] == ["Hello from a pipe."]
    assert elements[0].metadata.filetype == "audio/wav"


@pytest.mark.parametrize(
    "max_memory_bytes",
    [
        pytest.param(None, id="in-memory"),
        pytest.param(16, id="rolled"),
    ],
)
def test_named_nonseekable_audio_temp_suffix(monkeypatch, max_memory_bytes):
    """A named non-seekable MP3 gets the same `.mp3` temp file suffix as a seekable one."""
    if max_memory_bytes is not None:
        monkeypatch.setattr(auto, "_SPOOL_MAX_MEMORY_BYTES", max_memory_bytes)
    spools = []

    class RecordingSpool(tempfile.SpooledTemporaryFile):
        """Spool that records every instance created."""

        def __init__(self, *args, **kwargs):
            """Create the spool and remember it."""
            super().__init__(*args, **kwargs)
            spools.append(self)

    monkeypatch.setattr(auto.tempfile, "SpooledTemporaryFile", RecordingSpool)
    calls = []

    def fake_transcribe(path, language=None):
        """Record the temp file path and its bytes while it still exists."""
        with open(path, "rb") as f:
            calls.append((path, f.read()))
        return [{"text": "Hello from a pipe.", "start": 0.0, "end": 1.0}]

    seekable = io.BytesIO(_MP3_BYTES)
    seekable.name = "recording.mp3"
    stream = _NonSeekableBytesIO(_MP3_BYTES)
    stream.name = "recording.mp3"
    with patch("unstructured.partition.audio.SpeechToTextAgent.get_agent") as get_agent:
        get_agent.return_value.transcribe_segments.side_effect = fake_transcribe
        partition(file=seekable, content_type="audio/mpeg")
        elements = partition(file=stream, content_type="audio/mpeg")

    assert len(spools) == 1
    assert spools[0]._rolled is (max_memory_bytes is not None)
    assert spools[0].closed
    assert not stream.closed
    assert len(calls) == 2
    (seekable_path, _), (path, data) = calls
    assert data == _MP3_BYTES
    assert not os.path.exists(path)
    assert os.path.splitext(path)[1] == ".mp3"
    assert os.path.splitext(path)[1] == os.path.splitext(seekable_path)[1]
    assert [e.text for e in elements] == ["Hello from a pipe."]
    assert elements[0].metadata.filetype == "audio/mpeg"
    assert elements[0].metadata.filename is None
