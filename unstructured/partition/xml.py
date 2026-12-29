from __future__ import annotations

import codecs
import copy
import re
from io import BytesIO
from typing import IO, Any, Iterator, cast

from lxml import etree

from unstructured.chunking import add_chunking_strategy
from unstructured.documents.elements import Element, ElementMetadata, Text
from unstructured.file_utils.encoding import read_txt_file
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import (
    convert_to_bytes,
    exactly_one,
    rewind_if_spooled,
)
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.text import element_from_text
from unstructured.telemetry import partition_runtime_telemetry

DETECTION_ORIGIN: str = "xml"

_XML_DECLARED_ENCODING = re.compile(
    rb"""\A\s*<\?xml\s[^>]*?\bencoding\s*=\s*["']([A-Za-z][A-Za-z0-9._-]*)["']"""
)


@partition_runtime_telemetry("xml")
@apply_metadata(FileType.XML)
@add_chunking_strategy
def partition_xml(
    filename: str | None = None,
    *,
    file: IO[bytes] | None = None,
    text: str | None = None,
    encoding: str | None = None,
    xml_keep_tags: bool = False,
    xml_path: str | None = None,
    **kwargs: Any,
) -> list[Element]:
    """Partitions an XML document into its document elements.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    text
        The text of the XML file.
    encoding
        The encoding used to decode `filename` or `file`. When None, the XML parser detects
        the encoding when extracting text; when retaining tags, text encoding detection is used.
        The Python `utf-8-sig` codec and its aliases are accepted for UTF-8 with or without a BOM.
        EUC-KR, given here or in the XML declaration, is read as its superset CP949.
        Does not affect an already-decoded `text` input.
    xml_keep_tags
        If True, will retain the XML tags in the output. Otherwise it will simply extract
        the text from within the tags.
    xml_path
        The xml_path to use for extracting the text. Only used if xml_keep_tags=False.
    """
    exactly_one(filename=filename, file=file, text=text)

    elements: list[Element] = []

    metadata = ElementMetadata(
        filename=filename, last_modified=get_last_modified_date(filename) if filename else None
    )
    metadata.detection_origin = DETECTION_ORIGIN

    if xml_keep_tags:
        if filename:
            raw_text = _read_xml_text(filename=filename, encoding=encoding)
        elif file:
            raw_text = _read_xml_text(file=rewind_if_spooled(file), encoding=encoding)
        else:
            assert text is not None
            raw_text = text

        elements = [Text(text=raw_text, metadata=metadata)]

    else:
        leaf_elements = get_leaf_elements(
            filename=filename,
            file=file,
            text=text,
            xml_path=xml_path,
            encoding=encoding,
        )
        for leaf_element in leaf_elements:
            if leaf_element:
                element = element_from_text(leaf_element)
                element.metadata = copy.deepcopy(metadata)
                elements.append(element)

    return elements


def _names_euc_kr(encoding: str | None) -> bool:
    """True when `encoding` is a name of EUC-KR (`EUC-KR`, `ks_c_5601-1987`, ...).

    NOTE(rion): Korean documents labelled EUC-KR are routinely written in CP949 (UHC), which
    adds the 8,822 Hangul syllables KS X 1001 lacks, such as "똠" and "뷁". The WHATWG Encoding
    Standard maps the EUC-KR label to windows-949 for that reason. CP949 is a superset, so
    reading these documents as CP949 keeps every strict EUC-KR document unchanged.
    """
    if encoding is None:
        return False
    try:
        return codecs.lookup(encoding).name == "euc_kr"
    except LookupError:
        return False


def _declared_encoding(source: str | bytes | IO[bytes] | None) -> str | None:
    """The encoding named in the XML declaration of `source`, without consuming the stream.

    `source` is a filename, the document's bytes or a binary stream. A stream that cannot seek,
    or a text-mode stream, has no declaration read from it.
    """
    if source is None:
        return None
    if isinstance(source, str):
        with open(source, "rb") as f:
            head = f.read(1024)
    elif isinstance(source, bytes):
        head = source[:1024]
    else:
        seekable = getattr(source, "seekable", None)
        if not callable(seekable) or not seekable():
            return None
        position = source.tell()
        try:
            head = source.read(1024)
        finally:
            source.seek(position)
        if not isinstance(head, bytes):
            return None
    match = _XML_DECLARED_ENCODING.match(head)
    return match.group(1).decode("ascii") if match else None


def _decode_euc_kr(data: bytes) -> str:
    """Decode `data` as strict EUC-KR, or as CP949 when strict EUC-KR fails.

    Strict EUC-KR comes first because only its codec composes KS X 1001 "makeup" sequences,
    which CP949 reads as separate jamo. Raises the EUC-KR error when CP949 fails too.
    """
    try:
        return data.decode("euc_kr")
    except UnicodeDecodeError as error:
        try:
            return data.decode("cp949")
        except UnicodeDecodeError:
            raise error from None


def _read_xml_text(
    filename: str = "", file: bytes | IO[bytes] | None = None, encoding: str | None = None
) -> str:
    """Read an XML document as text, tags included.

    EUC-KR, passed as `encoding` or named in the XML declaration, is read as strict EUC-KR and,
    when that fails, as its superset CP949 (see `_names_euc_kr()`). A declared-EUC-KR document
    that is valid UTF-8, or not valid CP949, is decoded by text encoding detection, as before.
    Every other input takes the `read_txt_file()` path unchanged.
    """
    if encoding is not None and _names_euc_kr(encoding):
        if filename:
            # -- text mode, like `read_txt_file()`, so line endings are translated as before --
            try:
                return read_txt_file(filename=filename, encoding=encoding)[1]
            except UnicodeDecodeError as error:
                try:
                    return read_txt_file(filename=filename, encoding="cp949")[1]
                except UnicodeDecodeError:
                    raise error from None
        assert file is not None
        content = file if isinstance(file, bytes) else file.read()
        return content if isinstance(content, str) else _decode_euc_kr(content)

    if encoding is None:
        if filename:
            if not _names_euc_kr(_declared_encoding(filename)):
                return read_txt_file(filename=filename)[1]
            with open(filename, "rb") as f:
                data = f.read()
        else:
            assert file is not None
            # -- `convert_to_bytes()` keeps the caller's stream position and accepts raw bytes and
            # -- text-mode files, as detection did --
            data = convert_to_bytes(file)
            if not _names_euc_kr(_declared_encoding(data)):
                return read_txt_file(file=data)[1]
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return _decode_euc_kr(data)
            except UnicodeDecodeError:
                pass
        return read_txt_file(file=data)[1]
    return read_txt_file(filename=filename, file=file, encoding=encoding)[1]


def get_leaf_elements(
    filename: str | None,
    file: IO[bytes] | None,
    text: str | None,
    xml_path: str | None,
    *,
    encoding: str | None = None,
) -> Iterator[str | None]:
    """Get leaf elements from the XML tree defined in filename, file, or text."""
    exactly_one(filename=filename, file=file, text=text)
    if filename:
        return _get_leaf_elements(filename, xml_path=xml_path, encoding=encoding)
    elif file:
        return _get_leaf_elements(
            file=rewind_if_spooled(file), xml_path=xml_path, encoding=encoding
        )
    else:
        # -- `text` is already decoded: its UTF-8 bytes must not be read with the declared
        # -- encoding, such as an EUC-KR declaration read as CP949 --
        b = BytesIO(bytes(cast(str, text), encoding="utf-8"))
        return _get_leaf_elements(b, xml_path=xml_path, encoding="UTF-8")


def _get_leaf_elements(
    file: str | IO[bytes],
    xml_path: str | None,
    *,
    encoding: str | None = None,
) -> Iterator[str | None]:
    """Parse the XML tree in a memory efficient manner if possible."""
    if _names_euc_kr(encoding if encoding is not None else _declared_encoding(file)):
        encoding = "CP949"
    elif encoding is not None:
        try:
            is_utf8_sig = codecs.lookup(encoding).name == "utf-8-sig"
        except LookupError:
            is_utf8_sig = False
        if is_utf8_sig:
            encoding = "UTF-8"

    events = ("start", "end", "comment", "pi")
    element_iterator = etree.iterparse(
        file, events=events, encoding=encoding, resolve_entities=False
    )
    # NOTE(alan) If xml_path is used for filtering, I've yet to find a good way to stream
    # elements through in a memory efficient way, so we bite the bullet and load it all into
    # memory.
    if xml_path is not None:
        # -- the root's start, after any comment or processing instruction ahead of it --
        element = next(node for event, node in element_iterator if event == "start")
        results = etree.XPath(xml_path)(element)
        # -- "text()", "@attr", "string()" and "count()" give strings or numbers, which have no tag
        if not isinstance(results, list) or not all(hasattr(node, "tag") for node in results):
            raise ValueError(f"xml_path must select elements, but got: {xml_path!r}")
        matches = [match for match in results if isinstance(match.tag, str)]
        selected = set(matches)
        for match in matches:
            # -- a match inside another match is already part of that one's text --
            if any(ancestor in selected for ancestor in match.iterancestors()):
                continue
            yield from _partition_events(etree.iterwalk(match, events=events), clear=False)
        return

    yield from _partition_events(element_iterator, clear=True)


# -- Pieces a run without text of its own holds, those of its inline children included, before
# -- they are emitted as blocks, so a long run of leaf elements, of blank elements nested at any
# -- depth, or of whitespace, is not kept until the document ends.
_MAX_PENDING_PIECES = 1000
# -- Characters of text such a run holds, its inline children's included, so a few long runs of
# -- whitespace below the piece limit are not kept until the document ends either.
_MAX_PENDING_CHARS = 1 << 20


class _Inline:
    """The pieces of an inline child element, and whether any of them is more than whitespace.

    `inner` is the text the element stands for on its own: its pieces, or for a wrapper around a
    single child, as `<paragraph> <content>...</content> </paragraph>`, that child's, without the
    wrapper's whitespace.
    """

    __slots__ = ("pieces", "nonblank", "inner")

    def __init__(self, pieces: list[str | _Inline], nonblank: bool, inner: list[str | _Inline]):
        self.pieces = pieces
        self.nonblank = nonblank
        self.inner = inner


class _Run:
    """The text of an element since its last structural child, kept as pieces until it is final.

    A piece is text of the element itself (its `.text` or a child's tail) or an inline child,
    whose pieces are referenced rather than copied, so nested inline elements are joined once.
    """

    __slots__ = ("pieces", "has_text", "items", "weight", "size")

    def __init__(self):
        self.pieces: list[str | _Inline] = []
        # -- text of the element itself that is more than whitespace --
        self.has_text = False
        # -- inline children with text that is more than whitespace --
        self.items = 0
        # -- the pieces held, counting those of inline children, which `pieces` only references --
        self.weight = 0
        # -- the characters of text held, counting those of inline children --
        self.size = 0

    @property
    def nonblank(self) -> bool:
        return self.has_text or self.items > 0

    def add_text(self, text: str | None) -> None:
        if text:
            self.pieces.append(text)
            self.weight += 1
            self.size += len(text)
            self.has_text = self.has_text or not text.isspace()

    def add_inline(self, child: _Run) -> None:
        inner = child.pieces
        if not child.has_text and child.items == 1:
            inner = next(p.inner for p in child.pieces if isinstance(p, _Inline) and p.nonblank)
        self.pieces.append(_Inline(child.pieces, child.nonblank, inner))
        self.weight += child.weight + 1
        self.size += child.size
        self.items += child.nonblank

    @property
    def over_budget(self) -> bool:
        """Whether the run holds too much to wait for text of its own, which would join it."""
        return not self.has_text and (
            self.weight >= _MAX_PENDING_PIECES or self.size >= _MAX_PENDING_CHARS
        )

    def blocks(self) -> Iterator[str]:
        """One text when the run has text of its own, as prose does, else one per inline child."""
        if self.has_text:
            yield _flatten(self.pieces)
            return
        for piece in self.pieces:
            if isinstance(piece, _Inline) and piece.nonblank:
                yield _flatten(piece.inner)


def _flatten(pieces: list[str | _Inline]) -> str:
    """The text of `pieces`, with the pieces of nested inline children, in document order."""
    texts: list[str] = []
    iterators = [iter(pieces)]
    while iterators:
        for piece in iterators[-1]:
            if isinstance(piece, str):
                texts.append(piece)
            else:
                iterators.append(iter(piece.pieces))
                break
        else:
            iterators.pop()
    return "".join(texts)


class _Frame:
    """An element that has started and not ended yet."""

    __slots__ = (
        "element",
        "clear",
        "run",
        "text_read",
        "tail_owner",
        "has_children",
        "structural",
    )

    def __init__(self, element: etree._Element, clear: bool):  # pyright: ignore[reportPrivateUsage]
        self.element = element
        # -- whether the tree may be changed, which the streaming route does to release text --
        self.clear = clear
        self.run = _Run()
        self.text_read = False
        # -- the last child node whose tail is not read yet --
        self.tail_owner: etree._Element | None = None  # pyright: ignore[reportPrivateUsage]
        self.has_children = False
        # -- whether the element has emitted texts already; its later runs are texts of its own --
        self.structural = False

    def catch_up(self) -> None:
        """Read the text that is complete by now: the element's own text before its first child,
        and the tail of its last child, once another child starts or the element ends."""
        if not self.text_read:
            self.run.add_text(self.element.text)
            self.text_read = True
        if self.tail_owner is not None:
            self.run.add_text(self.tail_owner.tail)
            if self.clear:
                # -- the run holds the tail now; the node, still attached, need not --
                self.tail_owner.tail = None
                # -- clearing a node keeps a native XML-tree placeholder; detach it once its
                # -- tail is consumed so a wide document does not retain every parsed sibling --
                self.element.remove(self.tail_owner)
            self.tail_owner = None


def _partition_events(
    events: Iterator[tuple[str, Any]],
    clear: bool,
) -> Iterator[str]:
    """The texts of the XML tree that `events` walk, in document order, as soon as each is final.

    An element with text of its own, as in `<p>The <b>quick</b> brown fox.</p>`, is one text that
    runs through its inline children. A container of separate texts, such as a record of fields
    or a list of items, is structural: its children's texts stay apart, and so do the runs of text
    around it in its ancestors, as in `<body>Inventory:<record>...</record></body>`. Text is read
    only when the parser has finished it, at the end of an element or of a later sibling.
    """
    stack: list[_Frame] = []
    # -- the frames below this index have nothing pending: no run, text or tail. Whatever gives a
    # -- frame pending text lowers it to that frame, or a flush would skip the frame and emit its
    # -- text after texts that follow it --
    clean = 0

    def flush() -> Iterator[str]:
        """Emit what the open elements hold, outermost first, ahead of the texts that follow."""
        nonlocal clean
        for frame in stack[clean:]:
            frame.catch_up()
            if frame.run.pieces:
                yield from frame.run.blocks()
                frame.run = _Run()
            frame.structural = True
        clean = len(stack)

    for event, node in events:
        if event == "start":
            if stack:
                stack[-1].catch_up()
                stack[-1].has_children = True
                if stack[-1].run.over_budget:
                    yield from flush()
            stack.append(_Frame(node, clear))
        elif event in ("comment", "pi"):
            # -- a comment or processing instruction adds only its tail, to its parent's text --
            if stack and node.getparent() is stack[-1].element:
                stack[-1].catch_up()
                if stack[-1].run.over_budget:
                    yield from flush()
                stack[-1].tail_owner = node
                clean = min(clean, len(stack) - 1)
        elif event == "end":
            frame = stack.pop()
            clean = min(clean, max(len(stack) - 1, 0))
            frame.catch_up()
            run = frame.run
            if not frame.structural and frame.has_children and not run.has_text and run.items > 1:
                yield from flush()
                frame.structural = True
            if frame.structural or not stack:
                yield from run.blocks()
            else:
                parent = stack[-1]
                parent.run.add_inline(run)
                if parent.run.over_budget:
                    yield from flush()
            if stack:
                stack[-1].tail_owner = node
                clean = min(clean, len(stack) - 1)
            if clear:
                # -- the tail is text of the parent, read once the parent has it complete --
                node.clear(keep_tail=True)
