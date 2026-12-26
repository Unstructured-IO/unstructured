"""A `soffice` that hangs must not block the caller, nor the conversions that follow."""

import os
from pathlib import Path

import psutil
import pytest

from test_unstructured.unit_utils import example_doc_path
from unstructured.partition.common import common
from unstructured.partition.doc import partition_doc
from unstructured.partition.ppt import partition_ppt

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in soffice is a shell script")


@pytest.fixture
def fake_soffice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Put a `soffice` on PATH that, like the real one, runs `soffice.bin` and waits for it."""

    def install(soffice_bin: str) -> None:
        for name, body in (("soffice", '"$0.bin" "$@"'), ("soffice.bin", soffice_bin)):
            script = tmp_path / name
            script.write_text(f"#!/bin/sh\n{body}\n")
            script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    return install


def _is_running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def test_convert_office_doc_stops_a_soffice_that_hangs(fake_soffice, tmp_path, monkeypatch):
    fake_soffice('sleep 60 & echo $$ $! > "$0.pids"; wait')
    monkeypatch.setattr(common, "_SOFFICE_TIMEOUT_SECONDS", 2)

    with pytest.raises(TimeoutError, match="soffice did not finish within 2 seconds"):
        common.convert_office_doc("hangs.doc", str(tmp_path))

    soffice_bin, sleep = map(int, (tmp_path / "soffice.bin.pids").read_text().split())
    assert not _is_running(sleep)
    # -- not even as a zombie, which `_is_soffice_running()` would report --
    assert not psutil.pid_exists(soffice_bin)


@pytest.mark.parametrize(
    ("partition", "filename"),
    [(partition_doc, "simple.doc"), (partition_ppt, "fake-power-point.ppt")],
)
def test_partitioners_report_a_soffice_that_hangs(partition, filename, fake_soffice, monkeypatch):
    fake_soffice("sleep 60")
    monkeypatch.setattr(common, "_SOFFICE_TIMEOUT_SECONDS", 0.5)

    with pytest.raises(TimeoutError, match="soffice did not finish"):
        partition(filename=example_doc_path(filename))


def test_convert_office_doc_logs_the_output_of_a_soffice_that_finishes(
    fake_soffice, tmp_path, caplog
):
    fake_soffice('echo "converting $6"; echo "no export filter" >&2; exit 3')
    caplog.set_level("INFO", logger="unstructured")

    common.convert_office_doc("report.doc", str(tmp_path))

    assert "converting report.doc" in caplog.text
    assert "soffice failed to convert to format docx with code 3" in caplog.text
    assert "no export filter" in caplog.text
