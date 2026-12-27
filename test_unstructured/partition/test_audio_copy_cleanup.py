import contextlib
from io import BytesIO
from pathlib import Path

import pytest

from unstructured.file_utils.model import FileType
from unstructured.partition import audio


@pytest.mark.parametrize("failure", [OSError("read failed"), KeyboardInterrupt()])
@pytest.mark.parametrize("partial", [False, True])
def test_audio_copy_failure_removes_the_temporary_file(
    tmp_path, monkeypatch, mocker, failure, partial
):
    class FailingStream(BytesIO):
        def read(self, size=-1):
            if partial and self.tell() == 0:
                return super().read(4)
            raise failure

    monkeypatch.setattr(audio.tempfile, "tempdir", str(tmp_path))
    mocker.patch.object(audio, "detect_filetype", return_value=FileType.WAV)
    get_agent = mocker.patch.object(audio.SpeechToTextAgent, "get_agent")
    stream = FailingStream(b"RIFFaudio data")

    with pytest.raises(type(failure)) as caught:
        audio.partition_audio(file=stream, metadata_filename="recording.wav")

    assert caught.value is failure
    assert list(tmp_path.iterdir()) == []
    assert not stream.closed
    get_agent.assert_not_called()


@pytest.mark.parametrize("agent_fails", [False, True])
def test_audio_copy_is_available_to_the_agent_then_removed(
    tmp_path, monkeypatch, mocker, agent_fails
):
    monkeypatch.setattr(audio.tempfile, "tempdir", str(tmp_path))
    mocker.patch.object(audio, "detect_filetype", return_value=FileType.WAV)
    agent = mocker.patch.object(audio.SpeechToTextAgent, "get_agent").return_value
    payload = b"RIFFaudio data"

    def transcribe(path, *, language):
        assert Path(path).read_bytes() == payload
        assert language == "en"
        if agent_fails:
            raise RuntimeError("transcription failed")
        return []

    agent.transcribe_segments.side_effect = transcribe
    stream = BytesIO(payload)
    if agent_fails:
        with pytest.raises(RuntimeError, match="transcription failed"):
            audio.partition_audio(file=stream, metadata_filename="recording.wav", language="en")
    else:
        assert (
            audio.partition_audio(file=stream, metadata_filename="recording.wav", language="en")
            == []
        )

    assert list(tmp_path.iterdir()) == []
    assert not stream.closed


@pytest.mark.parametrize("agent_fails", [False, True])
@pytest.mark.parametrize("seekable", [False, True])
def test_audio_copy_in_a_relative_temp_dir_is_removed(
    tmp_path, monkeypatch, mocker, seekable, agent_fails
):
    """`GLOBAL_WORKING_DIR` and `TMPDIR` can be relative, but the copy has an absolute path."""

    class Stream(BytesIO):
        def seekable(self):
            return seekable

    monkeypatch.chdir(tmp_path)
    Path("cache").mkdir()
    monkeypatch.setattr(audio.tempfile, "tempdir", "cache")
    mocker.patch.object(audio, "detect_filetype", return_value=FileType.WAV)
    agent = mocker.patch.object(audio.SpeechToTextAgent, "get_agent").return_value
    seen = []

    def transcribe(path, *, language):
        seen.append(Path(path).read_bytes())
        if agent_fails:
            raise RuntimeError("transcription failed")
        return []

    agent.transcribe_segments.side_effect = transcribe
    with pytest.raises(RuntimeError) if agent_fails else contextlib.nullcontext():
        audio.partition_audio(file=Stream(b"RIFFaudio data"), metadata_filename="recording.wav")

    assert seen == [b"RIFFaudio data"]
    assert list(Path("cache").iterdir()) == []


def test_audio_copy_is_removed_when_the_temp_dir_changes_during_transcription(
    tmp_path, monkeypatch, mocker
):
    monkeypatch.setattr(audio.tempfile, "tempdir", str(tmp_path))
    mocker.patch.object(audio, "detect_filetype", return_value=FileType.WAV)
    agent = mocker.patch.object(audio.SpeechToTextAgent, "get_agent").return_value

    def transcribe(path, *, language):
        monkeypatch.setattr(audio.tempfile, "tempdir", str(tmp_path / "elsewhere"))
        return []

    agent.transcribe_segments.side_effect = transcribe
    audio.partition_audio(file=BytesIO(b"RIFFaudio data"), metadata_filename="recording.wav")

    assert list(tmp_path.iterdir()) == []


def test_audio_file_given_by_name_is_kept_even_inside_the_temp_dir(tmp_path, monkeypatch, mocker):
    monkeypatch.setattr(audio.tempfile, "tempdir", str(tmp_path))
    mocker.patch.object(audio, "detect_filetype", return_value=FileType.WAV)
    agent = mocker.patch.object(audio.SpeechToTextAgent, "get_agent").return_value
    agent.transcribe_segments.return_value = []
    recording = tmp_path / "recording.wav"
    recording.write_bytes(b"RIFFaudio data")

    audio.partition_audio(filename=str(recording))

    assert recording.read_bytes() == b"RIFFaudio data"
