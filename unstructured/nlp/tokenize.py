from __future__ import annotations

import hashlib
import importlib
import logging
import os
import re
import shutil
import sys
import sysconfig
import tempfile
import urllib.error
import urllib.request
from functools import lru_cache, wraps
from typing import TYPE_CHECKING, Callable, Final, List, Protocol, Tuple, TypeVar, cast

import spacy
from filelock import FileLock

from unstructured.partition.utils.config import env_config

if TYPE_CHECKING:
    from functools import _CacheInfo, _CacheParameters

logger = logging.getLogger(__name__)

CACHE_MAX_SIZE: Final[int] = 128
# -- Characters, not bytes: `Doc` size tracks token count, which tracks characters rather
# -- than UTF-8 width. Element text is a paragraph or a table cell, so 8,192 covers it. --
MAX_CACHEABLE_CHARS: Final[int] = 8192

# NOTE(shlokbam): The English spaCy model does not reliably treat the danda (।) and double
# danda (॥), the sentence terminators of Hindi, Bengali and other Indic scripts, as sentence
# ends, so split on them after spaCy's own sentence segmentation.
_DANDA_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[।॥])\s+")

_SPACY_MODEL_NAME: Final[str] = "en_core_web_sm"
_SPACY_MODEL_VERSION: Final[str] = "3.8.0"
_SPACY_MODEL_URL: Final[str] = (
    f"https://github.com/explosion/spacy-models/releases/download/"
    f"{_SPACY_MODEL_NAME}-{_SPACY_MODEL_VERSION}/"
    f"{_SPACY_MODEL_NAME}-{_SPACY_MODEL_VERSION}-py3-none-any.whl"
)
_SPACY_MODEL_SHA256: Final[str] = "1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85"


_DOWNLOAD_TIMEOUT_SECONDS: Final[int] = 120


def _install_lock_path() -> str:
    """Path of the lock that serializes every process installing this model.

    The identity of the lock is the installation destination. A lock derived from
    `tempfile.gettempdir()` is not shared: when `GLOBAL_WORKING_DIR_ENABLED` is set, the
    configuration points `tempfile` at a directory that is unique per process group, so two
    workers installing into the same site-packages would take two different locks and could
    replace the model directory under each other.
    """
    site_packages = sysconfig.get_paths()["purelib"]
    return os.path.join(site_packages, f"{_SPACY_MODEL_NAME}.install.lock")


def _download_with_timeout(url: str, dest: str) -> None:
    """Download a URL to a local file with a socket-level timeout."""
    try:
        with urllib.request.urlopen(url, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as resp:
            with open(dest, "wb") as out:
                shutil.copyfileobj(resp, out)
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Failed to download spaCy model from {url}: {exc}. "
            "Check your network connection and try again, or pre-install the model with: "
            f"python -m spacy download {_SPACY_MODEL_NAME}"
        ) from exc


def _install_spacy_model() -> None:
    """Download and install the pinned spaCy model wheel using the `installer` library."""
    from installer import install
    from installer.destinations import SchemeDictionaryDestination
    from installer.sources import WheelFile
    from installer.utils import get_launcher_kind

    paths = sysconfig.get_paths()
    site_packages = paths["purelib"]
    # Keep staging on the destination filesystem. A cross-device move copies files
    # one by one, exposing an incomplete package to readers outside the install lock.
    with (
        tempfile.TemporaryDirectory() as tmp,
        tempfile.TemporaryDirectory(dir=site_packages) as staging,
    ):
        whl_path = os.path.join(tmp, f"{_SPACY_MODEL_NAME}-{_SPACY_MODEL_VERSION}-py3-none-any.whl")
        logger.info("Downloading spaCy model %s %s …", _SPACY_MODEL_NAME, _SPACY_MODEL_VERSION)
        _download_with_timeout(_SPACY_MODEL_URL, whl_path)

        with open(whl_path, "rb") as f:
            sha256 = hashlib.sha256(f.read()).hexdigest()
        if sha256 != _SPACY_MODEL_SHA256:
            raise RuntimeError(
                f"Hash mismatch for {_SPACY_MODEL_NAME}: "
                f"expected {_SPACY_MODEL_SHA256}, got {sha256}"
            )

        staged_paths = paths.copy()
        staged_paths["purelib"] = staging
        staged_paths["platlib"] = staging

        destination = SchemeDictionaryDestination(
            staged_paths,
            interpreter=sys.executable,
            script_kind=get_launcher_kind(),
        )
        with WheelFile.open(whl_path) as source:
            install(source=source, destination=destination, additional_metadata={})

        # spaCy discovers the model via its distribution metadata. Publish that
        # last, after the complete package can be imported by the unlocked first load.
        for item in sorted(os.listdir(staging), key=lambda name: name.endswith(".dist-info")):
            src = os.path.join(staging, item)
            dst = os.path.join(site_packages, item)
            try:
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                elif os.path.exists(dst):
                    os.remove(dst)
                os.rename(src, dst)
            except OSError as exc:
                raise RuntimeError(
                    f"Failed to install {_SPACY_MODEL_NAME} to {site_packages}: {exc}. "
                    "Ensure the site-packages directory is writable, or pre-install the model "
                    f"with: python -m spacy download {_SPACY_MODEL_NAME}"
                ) from exc

    logger.info("Installed %s %s", _SPACY_MODEL_NAME, _SPACY_MODEL_VERSION)


# Only tok2vec, tagger, parser (sentence boundaries), and sentencizer are used
# (pos_tag and sent_tokenize). Excluding the remaining components saves ~7 MiB
# of model weights per process.
_SPACY_EXCLUDE = ["ner", "lemmatizer", "attribute_ruler"]


def _load_spacy_model() -> spacy.language.Language:
    try:
        return spacy.load(_SPACY_MODEL_NAME, exclude=_SPACY_EXCLUDE)
    except OSError:
        pass

    if not env_config.UNSTRUCTURED_SPACY_AUTO_INSTALL:
        # -- Fail before taking the lock: nobody installs in this configuration, and a
        # -- read-only site-packages would turn the opt-out into a permission error. --
        raise RuntimeError(
            f"spaCy model {_SPACY_MODEL_NAME} is not installed and runtime installation is "
            "disabled by UNSTRUCTURED_SPACY_AUTO_INSTALL. Pre-install it with: "
            f"python -m spacy download {_SPACY_MODEL_NAME}"
        )

    # -- Serialize installation across every process that writes this destination. The lock sits
    # -- beside the destination, so all of them derive the same path whatever temporary
    # -- directory the running configuration installed into `tempfile`. --
    with FileLock(_install_lock_path(), timeout=-1):
        # Double-check: another process may have installed while we waited.
        importlib.invalidate_caches()
        try:
            return spacy.load(_SPACY_MODEL_NAME, exclude=_SPACY_EXCLUDE)
        except OSError:
            pass
        _install_spacy_model()
        importlib.invalidate_caches()
        try:
            return spacy.load(_SPACY_MODEL_NAME, exclude=_SPACY_EXCLUDE)
        except OSError as exc:
            raise RuntimeError(
                f"Installed {_SPACY_MODEL_NAME} but spacy.load() still failed. "
                "Check site-packages permissions and installation integrity."
            ) from exc


@lru_cache(maxsize=1)
def _get_nlp() -> spacy.language.Language:
    """Load the spaCy model on first use and cache it for the lifetime of the process."""
    return _load_spacy_model()


@lru_cache(maxsize=CACHE_MAX_SIZE)
def _process_cached(text: str) -> spacy.tokens.Doc:
    """Memoized `_run_pipeline`, keyed on the text.

    `word_tokenize`, `pos_tag` and `sent_tokenize` each cache their own extracted view, so a
    caller that needs two of them for the same string previously paid for two identical pipeline
    runs. Classifying one element in `is_possible_narrative_text` reaches all three.
    """
    return _run_pipeline(text)


def _process(text: str) -> spacy.tokens.Doc:
    """Run the spaCy pipeline once. All public functions extract what they need from the Doc."""
    # -- str() handles numpy.str_ from OCR pipelines --
    text = str(text)
    # -- Docs are far heavier than the token lists the other caches hold, and this accepts text
    # -- up to spaCy's 1M-character limit. Cache the element-sized strings this is actually
    # -- called with; stream anything longer, where a repeat hit is unlikely to pay for the
    # -- residency.
    if len(text) > MAX_CACHEABLE_CHARS:
        return _run_pipeline(text)
    return _process_cached(text)


def _run_pipeline(text: str) -> spacy.tokens.Doc:
    """Feed `text` through spaCy, truncating to the model's limit if needed."""
    nlp = _get_nlp()
    if len(text) > nlp.max_length:
        logger.warning(
            "Input text of length %d exceeds spaCy max_length=%d; "
            "truncating for partition heuristics.",
            len(text),
            nlp.max_length,
        )
        # Prefer to cut at the last whitespace within the budget so we don't split a token.
        cut = text.rfind(" ", max(0, nlp.max_length - 256), nlp.max_length)
        truncated = text[: cut if cut != -1 else nlp.max_length]
        return nlp(truncated)
    return nlp(text)


def sent_tokenize(text: str) -> List[str]:
    """A wrapper so that we can cache the result of sentence tokenization as an
    immutable, while returning the expected return type (list)."""
    return list(_tokenize_for_cache(text))


_T = TypeVar("_T")


class _CachedList(Protocol[_T]):
    __name__: str
    __qualname__: str

    def __call__(self, text: str) -> List[_T]: ...
    def __wrapped__(self, text: str) -> List[_T]: ...
    def cache_clear(self) -> None: ...
    def cache_info(self) -> _CacheInfo: ...
    def cache_parameters(self) -> _CacheParameters: ...


def _cache_list(func: Callable[[str], List[_T]]) -> _CachedList[_T]:
    """Cache immutable values while keeping the public uncached list function."""

    @lru_cache(maxsize=CACHE_MAX_SIZE)
    def cached(text: str) -> Tuple[_T, ...]:
        return tuple(func(text))

    @wraps(func)
    def wrapped(text: str) -> List[_T]:
        return list(cached(text))

    result = cast(_CachedList[_T], wrapped)
    for name in ("cache_clear", "cache_info", "cache_parameters"):
        setattr(result, name, getattr(cached, name))
    return result


@_cache_list
def word_tokenize(text: str) -> List[str]:
    """Return caller-owned tokens."""
    return [token.text for token in _process(text)]


@_cache_list
def pos_tag(text: str) -> List[Tuple[str, str]]:
    """Return caller-owned part-of-speech tags."""
    return [(token.text, token.tag_) for token in _process(text)]


@lru_cache(maxsize=CACHE_MAX_SIZE)
def _tokenize_for_cache(text: str) -> Tuple[str, ...]:
    """A wrapper around the spaCy sentence tokenizer with LRU caching enabled."""
    return tuple(
        part for sent in _process(text).sents for part in _DANDA_SPLIT_RE.split(sent.text) if part
    )
