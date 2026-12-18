import importlib
import os
import tempfile
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("true", True),
        ("1", True),
        ("t", True),
        ("false", False),
        ("0", False),
        ("no", False),
    ],
)
def test_include_debug_metadata_parses_bool_string(monkeypatch, env_value, expected):
    from unstructured.partition.utils import constants

    monkeypatch.setenv("UNSTRUCTURED_INCLUDE_DEBUG_METADATA", env_value)
    try:
        importlib.reload(constants)
        assert constants.UNSTRUCTURED_INCLUDE_DEBUG_METADATA is expected
    finally:
        monkeypatch.undo()
        importlib.reload(constants)


def test_include_debug_metadata_defaults_to_false_when_unset(monkeypatch):
    from unstructured.partition.utils import constants

    monkeypatch.delenv("UNSTRUCTURED_INCLUDE_DEBUG_METADATA", raising=False)
    try:
        importlib.reload(constants)
        assert constants.UNSTRUCTURED_INCLUDE_DEBUG_METADATA is False
    finally:
        monkeypatch.undo()
        importlib.reload(constants)


def test_default_config():
    from unstructured.partition.utils.config import env_config

    assert env_config.IMAGE_CROP_PAD == 0


def test_get_tempdir_without_getpgid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Windows has no os.getpgid; the process temp dir must still resolve."""
    import unstructured.partition.utils.config as config_mod

    monkeypatch.delattr(config_mod.os, "getpgid", raising=False)
    config_mod.get_tempdir.cache_clear()
    try:
        tempdir = Path(config_mod.get_tempdir(str(tmp_path)))
        assert tempdir == tmp_path / "tmp" / str(os.getpid())
    finally:
        config_mod.get_tempdir.cache_clear()


def test_env_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("IMAGE_CROP_PAD", str(1))
    from unstructured.partition.utils.config import env_config

    assert env_config.IMAGE_CROP_PAD == 1


@pytest.mark.parametrize(
    ("value", "expected"), [(None, False), ("", False), ("0", False), ("1", True), ("true", True)]
)
def test_use_langdetect_rs(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool):
    if value is None:
        monkeypatch.delenv("UNSTRUCTURED_USE_LANGDETECT_RS", raising=False)
    else:
        monkeypatch.setenv("UNSTRUCTURED_USE_LANGDETECT_RS", value)
    from unstructured.partition.utils.config import env_config

    assert env_config.UNSTRUCTURED_USE_LANGDETECT_RS is expected


@pytest.mark.parametrize(
    ("value", "expected"), [(None, True), ("", True), ("0", False), ("1", True), ("false", False)]
)
def test_spacy_auto_install(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool):
    if value is None:
        monkeypatch.delenv("UNSTRUCTURED_SPACY_AUTO_INSTALL", raising=False)
    else:
        monkeypatch.setenv("UNSTRUCTURED_SPACY_AUTO_INSTALL", value)
    from unstructured.partition.utils.config import env_config

    assert env_config.UNSTRUCTURED_SPACY_AUTO_INSTALL is expected


def test_global_working_dir_defaults_to_the_user_cache(monkeypatch: pytest.MonkeyPatch):
    """The default location, asserted with the feature disabled so nothing is created."""
    monkeypatch.delenv("GLOBAL_WORKING_DIR", raising=False)
    monkeypatch.setenv("GLOBAL_WORKING_DIR_ENABLED", "false")
    from unstructured.partition.utils.config import env_config

    assert str(Path.home() / ".cache/unstructured") == env_config.GLOBAL_WORKING_DIR


def test_env_storage_disabled(monkeypatch: pytest.MonkeyPatch, isolated_global_working_dir: Path):
    monkeypatch.setenv("GLOBAL_WORKING_DIR_ENABLED", "false")
    from unstructured.partition.utils.config import env_config

    assert not env_config.GLOBAL_WORKING_DIR_ENABLED
    assert str(isolated_global_working_dir) == env_config.GLOBAL_WORKING_DIR
    assert not Path(env_config.GLOBAL_WORKING_PROCESS_DIR).is_dir()
    assert tempfile.gettempdir() != env_config.GLOBAL_WORKING_PROCESS_DIR


def test_env_storage_enabled(monkeypatch: pytest.MonkeyPatch, isolated_global_working_dir: Path):
    monkeypatch.setenv("GLOBAL_WORKING_DIR_ENABLED", "true")
    from unstructured.partition.utils.config import env_config

    assert env_config.GLOBAL_WORKING_DIR_ENABLED
    assert str(isolated_global_working_dir) == env_config.GLOBAL_WORKING_DIR

    process_dir = Path(env_config.GLOBAL_WORKING_PROCESS_DIR)
    assert process_dir.is_dir()
    assert tempfile.gettempdir() == str(process_dir)
    # -- the dir this test creates must be its own, not the pgid-keyed one every worker shares --
    assert isolated_global_working_dir in process_dir.parents
