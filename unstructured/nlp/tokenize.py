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
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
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
BATCH_SIZE: Final[int] = 256
# -- Every `Doc` in a batch stays alive until the batch ends, so the batch is bounded by its total
# -- size as well as its text count. An ordinary page is a few thousand characters and fits whole.
MAX_BATCH_CHARS: Final[int] = 8 * MAX_CACHEABLE_CHARS

_BATCH_DOCS: ContextVar[Mapping[str, spacy.tokens.Doc] | None] = ContextVar(
    "unstructured_batch_docs",
    default=None,
)
_CACHE_LOOKUP_ONLY: ContextVar[bool] = ContextVar("unstructured_cache_lookup_only", default=False)

_CLOSING_QUOTES: Final[str] = r"\"'\u201d\u2019\u00bb)\]\u300d\u300f\uff09"
# NOTE(shlokbam): The English spaCy model does not reliably treat the danda (।) and double
# danda (॥), the sentence terminators of Hindi, Bengali and other Indic scripts, as sentence
# ends, so split on them after spaCy's own sentence segmentation.
# NOTE(mehdifanai): Also split on Arabic/Persian `؟` (U+061F) and Urdu/Pashto `۔` (U+06D4),
# keeping any trailing closing quotes or brackets attached to the sentence that just ended.
_DANDA_SPLIT_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![।॥\u061f\u06d4])([।॥\u061f\u06d4]++[{_CLOSING_QUOTES}]*+)\s+"
)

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


class _DocNotCached(Exception):
    """Raised by `_process_cached` in place of running the pipeline during a cache lookup."""


@lru_cache(maxsize=CACHE_MAX_SIZE)
def _process_cached(text: str) -> spacy.tokens.Doc:
    """Memoized `_run_pipeline`, keyed on the text.

    `word_tokenize`, `pos_tag` and `sent_tokenize` each cache their own extracted view, so a
    caller that needs two of them for the same string previously paid for two identical pipeline
    runs. Classifying one element in `is_possible_narrative_text` reaches all three.
    """
    if _CACHE_LOOKUP_ONLY.get():
        raise _DocNotCached
    batch_docs = _BATCH_DOCS.get()
    if batch_docs is not None and text in batch_docs:
        return batch_docs[text]
    return _run_pipeline(text)


def _cached_doc(text: str) -> spacy.tokens.Doc | None:
    """Return the memoized `Doc` for `text`, or None, without ever running the pipeline.

    `lru_cache` has no lookup of its own, but it does not memoize a call that raises.
    """
    token = _CACHE_LOOKUP_ONLY.set(True)
    try:
        return _process_cached(text)
    except _DocNotCached:
        return None
    finally:
        _CACHE_LOOKUP_ONLY.reset(token)


def _run_pipeline(text: str) -> spacy.tokens.Doc:
    """Feed `text` through spaCy, truncating to the model's limit if needed."""
    nlp = _get_nlp()
    return nlp(_prepare_text(text, nlp))


def _prepare_text(text: str, nlp: spacy.language.Language) -> str:
    """Bound text to the model's limit before sending it through spaCy."""
    if len(text) > nlp.max_length:
        logger.warning(
            "Input text of length %d exceeds spaCy max_length=%d; "
            "truncating for partition heuristics.",
            len(text),
            nlp.max_length,
        )
        # Prefer to cut at the last whitespace within the budget so we don't split a token.
        cut = text.rfind(" ", max(0, nlp.max_length - 256), nlp.max_length)
        return text[: cut if cut != -1 else nlp.max_length]
    return text


def split_into_batches(texts: Sequence[str]) -> Iterator[range]:
    """Split `texts` into consecutive index ranges that each fit one `batch_process_texts` call.

    A range holds at most `BATCH_SIZE` texts and `MAX_BATCH_CHARS` characters. A text over
    `MAX_CACHEABLE_CHARS` doesn't count toward the characters because its `Doc` is never held.
    """
    start = 0
    batch_chars = 0
    for index, text in enumerate(texts):
        chars = len(text) if len(text) <= MAX_CACHEABLE_CHARS else 0
        if index - start >= BATCH_SIZE or batch_chars + chars > MAX_BATCH_CHARS:
            yield range(start, index)
            start = index
            batch_chars = 0
        batch_chars += chars
    if start < len(texts):
        yield range(start, len(texts))


@contextmanager
def batch_process_texts(
    texts: Iterable[str],
    *,
    batch_size: int = BATCH_SIZE,
) -> Iterator[None]:
    """Run spaCy over `texts` together, for reuse by the tokenizer helpers within this context.

    Texts whose `Doc` is already cached are not processed again, and new `Doc`s join that cache
    when the context exits, so text repeated on a later page costs nothing extra.

    The `Doc`s held here never cover more than `MAX_BATCH_CHARS` characters. A text over
    `MAX_CACHEABLE_CHARS`, or one that doesn't fit in the remaining budget, is left out and goes
    through the regular one-at-a-time path when a helper asks for it. Use `split_into_batches`
    to divide a longer sequence so that everything eligible is batched.

    `batch_size` is spaCy's pipeline execution batch.
    """
    docs: dict[str, spacy.tokens.Doc | None] = {}
    batch_chars = 0
    for text in texts:
        # -- str() handles numpy.str_ from OCR pipelines --
        text = str(text)
        if text in docs:
            # -- keep `docs` in order of last use, which is the order the cache is updated in --
            docs[text] = docs.pop(text)
            continue
        if len(text) > MAX_CACHEABLE_CHARS or batch_chars + len(text) > MAX_BATCH_CHARS:
            continue
        docs[text] = _cached_doc(text)
        batch_chars += len(text)

    uncached = [text for text, doc in docs.items() if doc is None]
    if uncached:
        nlp = _get_nlp()
        prepared = [_prepare_text(text, nlp) for text in uncached]
        docs.update(zip(uncached, nlp.pipe(prepared, batch_size=max(1, batch_size)), strict=True))

    token = _BATCH_DOCS.set(docs)
    try:
        yield
    finally:
        # -- Touch every text in order, so the cache ends up as if they had been processed one at
        # -- a time: the most recent ones stay, including those that were already cached.
        for text in docs:
            _process_cached(text)
        _BATCH_DOCS.reset(token)


def _process(text: str) -> spacy.tokens.Doc:
    """Run the spaCy pipeline once. All public functions extract what they need from the Doc.

    Inside `batch_process_texts`, the batched document is returned without another pipeline run.
    """
    # -- str() handles numpy.str_ from OCR pipelines --
    text = str(text)
    batch_docs = _BATCH_DOCS.get()
    if batch_docs is not None and text in batch_docs:
        return batch_docs[text]
    # -- Docs are far heavier than the token lists the other caches hold, and this accepts text
    # -- up to spaCy's 1M-character limit. Cache the element-sized strings this is actually
    # -- called with; stream anything longer, where a repeat hit is unlikely to pay for the
    # -- residency.
    if len(text) > MAX_CACHEABLE_CHARS:
        return _run_pipeline(text)
    return _process_cached(text)


def sent_tokenize(text: str) -> List[str]:
    """A wrapper so that we can cache the result of sentence tokenization as an
    immutable, while returning the expected return type (list)."""
    return list(_tokenize_for_cache(text))


# -- Full-width, Devanagari, Arabic and Urdu marks only ever end a sentence, so no model is needed
# -- for these. The English model doesn't recognize them. --
_UNAMBIGUOUS_CLOSERS: Final[str] = r"\u3002\uff01\uff1f\uff61\u0964\u0965\u061f\u06d4"
_UNAMBIGUOUS_SENTENCE_CLOSE: Final[re.Pattern[str]] = re.compile(
    rf"[{_UNAMBIGUOUS_CLOSERS}]+[{_CLOSING_QUOTES}]*"
)
# -- The closing punctuation of a sentence, including any quote or bracket that follows it. --
_SENTENCE_CLOSE: Final[re.Pattern[str]] = re.compile(
    rf"[.!?\u2026{_UNAMBIGUOUS_CLOSERS}][{_CLOSING_QUOTES}]*\Z"
)
# -- A list number or label: "2.", "a)", "IV.", "3.1.", "(b)". The model takes its period for the
# -- end of a sentence, but whatever comes before it ("a valid ID 2. Proof of address",
# -- "SECTION 5.", "Clause 12.") it usually belongs with the text after it, so no sentence is taken
# -- to end right after one. A sentence that really ends with a short number ("The answer is 5.")
# -- is then not a split point and the chunker uses an earlier one. Four-digit numbers such as
# -- years still end a sentence. Roman numerals have to be well formed, so "ill." is not one. --
_ROMAN_NUMERAL: Final[str] = (
    r"(?=[IVXLC])C{0,3}(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
    r"|(?=[ivxlc])c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
)
_ENUMERATOR: Final[re.Pattern[str]] = re.compile(
    rf"(?<!\S)\(?(?:\d{{1,3}}(?:\.\d+)*|[A-Za-z]|{_ROMAN_NUMERAL})[.)]\Z"
)
# -- Abbreviations that the model can take for the end of a sentence. "approx." never ends one; the
# -- others don't when a number follows them ("Art. 5 of the Convention", "Invoice No. 4471"). --
_APPROX: Final[re.Pattern[str]] = re.compile(r"(?<!\S)approx\.\Z")
_ABBREVIATION_BEFORE_NUMBER: Final[re.Pattern[str]] = re.compile(
    r"(?<!\S)(?:Arts?|Nos?|Nr|Sec|Secs|Vol|Vols|Ch|Fig|Figs|Eq|Ref|Para|pp?|vol|ch|fig|eq|para)\.\Z"
)
_NUMBER_NEXT: Final[re.Pattern[str]] = re.compile(r"\s*\d")
_SURROGATE: Final[re.Pattern[str]] = re.compile(r"[\ud800-\udfff]")


def sentence_ends(text: str) -> List[int]:
    """Offset in `text` of the end of each sentence, in ascending order.

    `text[:offset]` includes the closing punctuation of the sentence but not the whitespace after
    it. A sentence is only reported when it has closing punctuation, because where the model breaks
    unpunctuated text is a guess. No sentence is reported to end right after a list number or
    label such as "2.", "b)" or "IV.", so a sentence ending in a short number is not reported
    either. A German ordinal ("am 3. Mai") is not taken for the end of a sentence for the same
    reason.
    """
    ends = {match.end() for match in _UNAMBIGUOUS_SENTENCE_CLOSE.finditer(text)}
    if any(ch in text for ch in ".!?\u2026"):
        # -- spaCy raises on a lone surrogate, the replacement has the same length --
        for sent in _process(_SURROGATE.sub("\ufffd", text)).sents:
            # -- the model keeps the whitespace after a sentence ("\n", "  ") in that sentence --
            end = sent.end_char
            while end > sent.start_char and text[end - 1].isspace():
                end -= 1
            if end < len(text) and not text[end].isspace():
                continue
            window_start = max(0, end - 40)
            # -- never move an end to another position, only leave one out --
            if _ENUMERATOR.search(text, window_start, end) or _APPROX.search(
                text, window_start, end
            ):
                continue
            if _ABBREVIATION_BEFORE_NUMBER.search(text, window_start, end) and _NUMBER_NEXT.match(
                text, end
            ):
                continue
            if _SENTENCE_CLOSE.search(text, max(0, end - 8), end):
                ends.add(end)
    return sorted(ends)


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


def _split_unambiguous_sentences(text: str) -> Iterator[str]:
    """Split `text` after danda, Arabic/Persian `؟`, or Urdu/Pashto `۔` sentence terminators.

    Closing quotes and brackets immediately following a terminator stay attached to the sentence
    that just ended, and the separating whitespace is consumed.
    """
    start = 0
    for match in _DANDA_SPLIT_RE.finditer(text):
        yield text[start : match.end(1)]
        start = match.end()
    if start < len(text):
        yield text[start:]


@lru_cache(maxsize=CACHE_MAX_SIZE)
def _tokenize_for_cache(text: str) -> Tuple[str, ...]:
    """A wrapper around the spaCy sentence tokenizer with LRU caching enabled."""
    return tuple(
        part
        for sent in _process(text).sents
        for part in _split_unambiguous_sentences(sent.text)
        if part
    )
