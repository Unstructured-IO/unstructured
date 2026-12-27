"""Partition audio files into elements using speech-to-text transcription."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import IO, Any

from unstructured.chunking import add_chunking_strategy
from unstructured.documents.elements import Element, ElementMetadata, NarrativeText
from unstructured.file_utils.filetype import detect_filetype
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import exactly_one
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.utils.speech_to_text.speech_to_text_interface import (
    SpeechToTextAgent,
)
from unstructured.telemetry import (
    partition_runtime_telemetry,
    set_partition_document_type_from_mime,
)

_AUDIO_MIME_TYPE_FALLBACK = FileType.WAV.mime_type
_COPY_CHUNK_SIZE = 1024 * 1024

_NON_BLOCKING_STREAM_ERROR = (
    "audio `file` is a non-blocking stream with no data available yet; pass a blocking stream so"
    " the whole recording can be read"
)


@partition_runtime_telemetry()
@apply_metadata()
@add_chunking_strategy
def partition_audio(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    language: str | None = None,
    stt_agent: str | None = None,
    metadata_filename: str | None = None,
    metadata_last_modified: str | None = None,
    **kwargs: Any,
) -> list[Element]:
    """Partition an audio file into elements using speech-to-text transcription.

    Supports any audio format handled by the configured STT agent. The default Whisper
    agent accepts any format that ffmpeg supports (WAV, MP3, FLAC, M4A, OGG, OPUS, WEBM,
    and more). Transcription produces one NarrativeText element per segment, preserving
    segment-level timestamps in ``metadata.segment_start_seconds`` and
    ``metadata.segment_end_seconds``. Requires the optional ``audio`` extra:
    ``pip install "unstructured[audio]"``.

    .. note::
        Chunking retains the earliest start and latest end of the source segments in each
        chunk. These bounds describe the contributing segments, including any gaps between
        them. If one segment is split across text chunks, each fragment retains that segment's
        full interval; word-level timestamps are not inferred.
        With ``overlap_all=True``, the range also covers the source of the overlap text. A
        pre-chunk that emits no output carries its own time bounds into the next emitting
        pre-chunk; all fragments split from that pre-chunk retain the combined bounds. A terminal
        run with no following output produces no chunk. Only time bounds cross that boundary.

    Parameters
    ----------
    filename
        Path to the audio file.
    file
        File-like object opened in binary mode (e.g. ``open("audio.mp3", "rb")``). It is copied to
        a temporary file with no limit on recording size, temporary storage or read time; callers
        that need those limits must enforce them. A read that would block during the copy raises
        ``ValueError``, whether or not the stream is seekable. A non-seekable stream, such as a
        pipe or a streamed HTTP body, is read once, from its current position to EOF. The generic
        ``partition()`` still needs a seekable input.
    language
        Optional ISO 639-1 language code for the spoken language (e.g. ``"en"``).
        When ``None``, the speech-to-text agent may auto-detect.
    stt_agent
        Optional fully-qualified class name of the SpeechToTextAgent implementation.
        Defaults to the Whisper agent when the ``audio`` extra is installed.
    metadata_filename
        Filename to store in element metadata when partitioning from a file object.
    metadata_last_modified
        Last modified date to store in element metadata.
    """
    exactly_one(filename=filename, file=file)

    # Metadata from original input only (not the temp path); compute before any temp file lifecycle.
    last_modified = get_last_modified_date(filename) if filename else None

    audio_path: str
    if filename is not None:
        mime_type = _audio_mime_type(filename, None, metadata_filename)
        set_partition_document_type_from_mime(mime_type)
        audio_path = filename
    else:
        assert file is not None  # guaranteed by exactly_one()
        # -- a pipe or streamed HTTP body cannot be rewound, so it is read exactly once, straight
        # -- to disk, and its file-type is detected from that copy rather than from the stream --
        try:
            seekable = not hasattr(file, "seekable") or file.seekable()
        except AttributeError:
            # Streaming tar members delegate seekable() to a reader without that method.
            seekable = False
        if seekable:
            mime_type = _audio_mime_type(None, file, metadata_filename)
            # -- recorded before the copy, so a failed copy still reports its document type --
            set_partition_document_type_from_mime(mime_type)
            file.seek(0)
        audio_path = _copy_to_temp_file(file, _audio_suffix(file, metadata_filename))
        if not seekable:
            try:
                # -- opened by descriptor so the copy has no name of its own to be detected from --
                with open(os.open(audio_path, os.O_RDONLY), "rb") as copy:
                    mime_type = _audio_mime_type(None, copy, _name_hint(file, metadata_filename))
            except BaseException:
                Path(audio_path).unlink(missing_ok=True)
                raise
            set_partition_document_type_from_mime(mime_type)

    try:
        agent = SpeechToTextAgent.get_agent(stt_agent)
        segments = agent.transcribe_segments(audio_path, language=language)
    finally:
        # -- without `filename`, `audio_path` is always our own copy, wherever the temp dir is --
        if filename is None:
            Path(audio_path).unlink(missing_ok=True)

    if not segments:
        return []

    elements: list[Element] = []
    for seg in segments:
        text = seg["text"].strip()
        if not text:
            continue
        element = NarrativeText(text=text)
        element.metadata = ElementMetadata(
            filetype=mime_type,
            last_modified=last_modified,
            segment_start_seconds=seg["start"],
            segment_end_seconds=seg["end"],
        )
        element.metadata.detection_origin = "speech_to_text"
        elements.append(element)

    return elements


def _audio_mime_type(
    filename: str | None,
    file: IO[bytes] | None,
    metadata_filename: str | None,
) -> str:
    """Return the MIME type for the audio source, falling back to WAV when undetectable."""
    detected: FileType | None = None
    if filename is not None:
        detected = detect_filetype(file_path=filename)
    elif file is not None:
        detected = detect_filetype(
            file=file,
            metadata_file_path=metadata_filename,
        )
    if detected is not None and detected not in (FileType.UNK, FileType.EMPTY):
        return detected.mime_type
    return _AUDIO_MIME_TYPE_FALLBACK


def _name_hint(file: IO[bytes], metadata_filename: str | None) -> str | None:
    """Return the filename whose extension `detect_filetype()` would fall back to for `file`.

    That is `file.name` when it has an extension and `metadata_filename` otherwise, so a copy of a
    non-seekable stream gets the same MIME type as a seekable stream with the same names.
    """
    name = getattr(file, "name", None)
    if isinstance(name, os.PathLike):
        name = os.fspath(name)  # -- `str()` of a `PathLike` can be its repr, e.g. `os.DirEntry` --
    if isinstance(name, str) and Path(name).suffix:
        return name
    return metadata_filename


def _audio_suffix(file: IO[bytes], metadata_filename: str | None) -> str:
    """Return the file-extension suffix for a temp file that wraps `file`.

    Preference order:
    1. Extension of `metadata_filename` when provided (e.g. ".mp3" from "recording.mp3").
    2. Extension of `file.name` when the file object exposes a name (e.g. a real opened file).
    3. ".wav" as a safe fallback recognised by all STT backends.
    """
    for name in (metadata_filename, getattr(file, "name", None)):
        # -- `file.name` is an int file descriptor for `os.fdopen()` streams --
        if isinstance(name, (str, os.PathLike)) and name:
            suffix = Path(name).suffix
            if suffix and len(os.fsencode(suffix)) <= 32:
                return suffix
    return ".wav"


def _copy_to_temp_file(file: IO[bytes], suffix: str) -> str:
    """Copy `file` from its current position to a new temporary file and return its path.

    The copy is streamed in chunks, so a large recording is never held in memory. A read that
    returns `None` or raises `BlockingIOError` means a non-blocking stream has no data available
    *yet*, not that it ended, so it is rejected rather than transcribing a partial recording. The
    temporary file is removed whenever the copy fails, including when its final flush or close
    fails, and the first error is the one raised; `file` itself is left open for the caller.
    """
    # -- not a `with` block: its implicit close could raise past the cleanup below --
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)  # noqa: SIM115
    try:
        while True:
            try:
                chunk = file.read(_COPY_CHUNK_SIZE)
            except BlockingIOError as e:
                raise ValueError(_NON_BLOCKING_STREAM_ERROR) from e
            if chunk is None:
                raise ValueError(_NON_BLOCKING_STREAM_ERROR)
            if not chunk:
                break
            tmp.write(chunk)
        tmp.close()
    except BaseException:
        # -- the path is never returned on failure, so it must not outlive this call; a close
        # -- error here must not mask the original one nor skip the unlink --
        with contextlib.suppress(Exception):
            tmp.close()
        with contextlib.suppress(OSError):
            os.unlink(tmp.name)
        raise
    return tmp.name
