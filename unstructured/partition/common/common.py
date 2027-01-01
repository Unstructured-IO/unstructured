from __future__ import annotations

import copy
import numbers
import os
import shutil
import subprocess
from enum import Enum
from io import BufferedReader, BytesIO, TextIOWrapper
from multiprocessing.util import Finalize
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from typing import IO, TYPE_CHECKING, Any, Optional, TypeVar

import emoji

from unstructured.documents.coordinates import CoordinateSystem, PixelSpace
from unstructured.documents.elements import (
    TYPE_TO_TEXT_ELEMENT_MAP,
    CheckBox,
    CoordinatesMetadata,
    Element,
    ElementMetadata,
    ElementType,
    ListItem,
    PageBreak,
    Text,
)
from unstructured.logger import logger
from unstructured.nlp.patterns import ENUMERATED_BULLETS_RE, UNICODE_BULLETS_RE

if TYPE_CHECKING:
    from unstructured_inference.inference.layout import PageLayout
    from unstructured_inference.inference.layoutelement import LayoutElement


def normalize_layout_element(
    layout_element: LayoutElement | Element | dict[str, Any],
    coordinate_system: Optional[CoordinateSystem] = None,
    infer_list_items: bool = True,
    source_format: Optional[str] = "html",
) -> Element | list[Element]:
    """Converts an unstructured_inference LayoutElement object to an unstructured Element."""

    if isinstance(layout_element, Element) and source_format == "html":
        return layout_element

    # NOTE(alan): Won't the lines above ensure this never runs (PageBreak is a subclass of Element)?
    if isinstance(layout_element, PageBreak):
        return PageBreak(text="")

    if not isinstance(layout_element, dict):
        layout_dict = layout_element.to_dict()
    else:
        layout_dict = layout_element

    text = layout_dict.get("text", "")
    # Both `coordinates` and `coordinate_system` must be present
    # in order to add coordinates metadata to the element.
    coordinates = layout_dict.get("coordinates") if coordinate_system else None
    element_type = layout_dict.get("type")
    prob = layout_dict.get("prob")
    aux_origin = layout_dict.get("source", None)
    origin = None
    if isinstance(layout_dict.get("is_extracted"), Enum):
        is_extracted = layout_dict["is_extracted"].value
    else:
        is_extracted = None
    if aux_origin:
        origin = aux_origin.value
    if prob and isinstance(prob, (int, str, float, numbers.Number)):
        class_prob_metadata = ElementMetadata(detection_class_prob=float(prob))  # type: ignore
    else:
        class_prob_metadata = ElementMetadata()
    class_prob_metadata.is_extracted = is_extracted
    common_kwargs = {
        "coordinates": coordinates,
        "coordinate_system": coordinate_system,
        "metadata": class_prob_metadata,
        "detection_origin": origin,
    }
    if element_type == ElementType.LIST:
        if infer_list_items:
            return layout_list_to_list_items(
                text,
                **common_kwargs,
            )
        else:
            return ListItem(
                text=text,
                **common_kwargs,
            )

    elif element_type in TYPE_TO_TEXT_ELEMENT_MAP:
        assert isinstance(element_type, str)  # Added to resolve type-error
        _element_class = TYPE_TO_TEXT_ELEMENT_MAP[element_type]
        _element_class = _element_class(
            text=text,
            **common_kwargs,
        )
        if element_type == ElementType.HEADLINE:
            _element_class.metadata.category_depth = 1
        elif element_type == ElementType.SUB_HEADLINE:
            _element_class.metadata.category_depth = 2
        return _element_class
    elif element_type in [
        ElementType.CHECK_BOX_CHECKED,
        ElementType.CHECK_BOX_UNCHECKED,
        ElementType.RADIO_BUTTON_CHECKED,
        ElementType.RADIO_BUTTON_UNCHECKED,
        ElementType.CHECKED,
        ElementType.UNCHECKED,
    ]:
        checked = element_type in [
            ElementType.CHECK_BOX_CHECKED,
            ElementType.RADIO_BUTTON_CHECKED,
            ElementType.CHECKED,
        ]
        return CheckBox(
            checked=checked,
            control_type=(
                "radio"
                if element_type
                in (ElementType.RADIO_BUTTON_CHECKED, ElementType.RADIO_BUTTON_UNCHECKED)
                else "checkbox"
            ),
            **common_kwargs,
        )
    else:
        return Text(
            text=text,
            **common_kwargs,
        )


def layout_list_to_list_items(
    text: Optional[str],
    coordinates: Optional[tuple[tuple[float, float], ...]],
    coordinate_system: Optional[CoordinateSystem],
    metadata: Optional[ElementMetadata],
    detection_origin: Optional[str],
) -> list[Element]:
    """Converts a list LayoutElement to a list of ListItem elements."""
    split_items = ENUMERATED_BULLETS_RE.split(text) if text else []
    # NOTE(robinson) - this means there wasn't a match for the enumerated bullets
    if len(split_items) == 1:
        split_items = UNICODE_BULLETS_RE.split(text) if text else []

    list_items: list[Element] = []
    for text_segment in split_items:
        if len(text_segment.strip()) > 0:
            # Both `coordinates` and `coordinate_system` must be present
            # in order to add coordinates metadata to the element.
            item = ListItem(
                text=text_segment.strip(),
                coordinates=coordinates,
                coordinate_system=coordinate_system,
                # -- each item mutates metadata later (page number, filename, parent_id), so they
                # -- cannot share one ElementMetadata instance --
                metadata=copy.deepcopy(metadata) if metadata is not None else None,
                detection_origin=detection_origin,
            )
            list_items.append(item)

    return list_items


def add_element_metadata(
    element: Element,
    filename: Optional[str] = None,
    filetype: Optional[str] = None,
    page_number: Optional[int] = None,
    url: Optional[str] = None,
    text_as_html: Optional[str] = None,
    coordinates: Optional[tuple[tuple[float, float], ...]] = None,
    coordinate_system: Optional[CoordinateSystem] = None,
    image_path: Optional[str] = None,
    detection_origin: Optional[str] = None,
    languages: Optional[list[str]] = None,
    **kwargs: Any,
) -> Element:
    """Adds document metadata to the document element.

    Document metadata includes information like the filename, source url, and page number.
    """

    coordinates_metadata = (
        CoordinatesMetadata(
            points=coordinates,
            system=coordinate_system,
        )
        if coordinates is not None and coordinate_system is not None
        else None
    )
    links = element.links if hasattr(element, "links") and len(element.links) > 0 else None
    link_urls = [link.get("url") for link in links] if links else None
    link_texts = [link.get("text") for link in links] if links else None
    link_start_indexes = [link.get("start_index") for link in links] if links else None
    emphasized_texts = (
        element.emphasized_texts
        if hasattr(element, "emphasized_texts") and len(element.emphasized_texts) > 0
        else None
    )
    emphasized_text_contents = (
        [emphasized_text.get("text") for emphasized_text in emphasized_texts]
        if emphasized_texts
        else None
    )
    emphasized_text_tags = (
        [emphasized_text.get("tag") for emphasized_text in emphasized_texts]
        if emphasized_texts
        else None
    )
    depth = element.metadata.category_depth if element.metadata.category_depth else None

    metadata = ElementMetadata(
        coordinates=coordinates_metadata,
        filename=filename,
        filetype=filetype,
        page_number=page_number,
        url=url,
        text_as_html=text_as_html,
        link_urls=link_urls,
        link_texts=link_texts,
        link_start_indexes=link_start_indexes,
        emphasized_text_contents=emphasized_text_contents,
        emphasized_text_tags=emphasized_text_tags,
        category_depth=depth,
        image_path=image_path,
        languages=languages,
    )
    element.metadata.update(metadata)
    if detection_origin is not None:
        element.metadata.detection_origin = detection_origin
    return element


def remove_element_metadata(layout_elements: list[Element]) -> list[Element]:
    """Removes document metadata from the document element.

    Document metadata includes information like the filename, source url, and page number.
    """
    elements: list[Element] = []
    metadata = ElementMetadata()
    for layout_element in layout_elements:
        element = normalize_layout_element(layout_element)
        if isinstance(element, list):
            for _element in element:
                _element.metadata = metadata
            elements.extend(element)
        else:
            element.metadata = metadata
            elements.append(element)
    return elements


def _decode_soffice_output(raw: bytes) -> str:
    """Decode and strip `soffice` output, tolerating a non-UTF-8 console encoding.

    LibreOffice echoes the input path using the console encoding, which on Windows is the locale
    codepage rather than UTF-8. A name or path containing multi-byte characters therefore makes
    a strict decode raise `UnicodeDecodeError`, and `partition_doc()` / `partition_ppt()` fail
    on a file they could otherwise have converted. This output is only used for logging and
    for an is-it-empty check, so an approximate rendering is preferable to an exception.

    `backslashreplace` (rather than `replace`) keeps the result pure ASCII, so the line still
    reaches a handler whose stream uses the locale encoding -- a `logging.FileHandler` on the
    same Windows box cannot encode U+FFFD and would drop the whole record. The escaped bytes
    are also more diagnostic than `?`. `b""` still decodes to `""`, so the empty-stdout check
    in `convert_office_doc()` is unaffected.
    """
    return raw.decode("utf-8", errors="backslashreplace").strip()


# -- the directory LibreOffice writes its profile state into inside a `UserInstallation`
_SOFFICE_PROFILE_SUBDIRECTORY = "user"

# -- process-wide home of the initialized profile every conversion is copied from. Created on
# -- first use so that a process that never converts an Office document does not pay for it.
_profile_lock = Lock()
_initialized_profile_directory: Optional[TemporaryDirectory] = None


def _reset_profile_lock_after_fork() -> None:
    # The thread that held the lock may not exist in the child process.
    global _profile_lock
    _profile_lock = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_profile_lock_after_fork)


def _soffice_not_found() -> FileNotFoundError:
    return FileNotFoundError(
        """soffice command was not found. Please install libreoffice
on your system and try again.

- Install instructions: https://www.libreoffice.org/get-help/install-howto/
- Mac: https://formulae.brew.sh/cask/libreoffice
- Debian: https://wiki.debian.org/LibreOffice""",
    )


def _run_soffice(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(command, capture_output=True)
    except FileNotFoundError as exc:
        raise _soffice_not_found() from exc


def _initialized_profile() -> Path:
    """Return the path of a LibreOffice profile that has completed its first-run setup.

    LibreOffice initializes a profile the first time it starts with it, and a direct `soffice.bin`
    launch exits 81 (EXITHELPER_NORMAL_RESTART) to ask the launcher to start again. Doing that for
    every conversion costs a full LibreOffice start. The profile is instead initialized once here
    and copied for each conversion with `shutil.copytree()`, which was about 30 ms on macOS and
    3 ms in CI -- far less than the ~1.4 s a first start adds there.

    The directory lives in a process-wide temporary directory rather than per call for exactly
    that reason, and is created on first use so a process that never converts anything does not
    pay for it. LibreOffice never runs against it: each conversion gets its own copy, so
    concurrent conversions cannot share an instance.
    """
    global _initialized_profile_directory

    with _profile_lock:
        if _initialized_profile_directory is not None:
            cached_path = Path(_initialized_profile_directory.name)
            if (cached_path / _SOFFICE_PROFILE_SUBDIRECTORY).is_dir():
                return cached_path

        # LibreOffice creates user/ early. Publish the template only after setup exits.
        directory = TemporaryDirectory(prefix="unstructured-soffice-", ignore_cleanup_errors=True)
        profile_path = Path(directory.name)
        user_directory = profile_path / _SOFFICE_PROFILE_SUBDIRECTORY
        # -- A conversion is what makes LibreOffice write `user/`, and it has run since long before
        # -- newer flags like `--terminate_after_init` existed, so this initializes on every
        # -- version we support. The output is thrown away; only the profile is wanted.
        with TemporaryDirectory(prefix="unstructured-soffice-init-") as scratch_directory:
            command = [
                "soffice",
                f"-env:UserInstallation={profile_path.resolve().as_uri()}",
                "--headless",
                "--convert-to",
                "txt",
                "--outdir",
                scratch_directory,
                # -- LibreOffice needs a real input; a missing one is a cheap way to make the
                # -- process start, set up the profile, and exit without writing a document.
                str(Path(scratch_directory) / "unstructured-office-profile-init.doc"),
            ]
            # The missing input can produce a nonzero exit even after successful setup.
            for _ in range(2):
                output = _run_soffice(command)
                if output.returncode == 81:
                    continue
                break
        if output.returncode < 0 or not user_directory.is_dir():
            raise RuntimeError(
                f"soffice could not initialize a LibreOffice profile (code {output.returncode}). "
                f"{_decode_soffice_output(output.stderr)}"
            )

        # Fork and forkserver workers may skip TemporaryDirectory's interpreter cleanup.
        Finalize(None, directory.cleanup, exitpriority=0)
        _initialized_profile_directory = directory
        return profile_path


def convert_office_doc(
    input_filename: str,
    output_directory: str,
    target_format: str = "docx",
    target_filter: Optional[str] = None,
    wait_for_soffice_ready_time_out: int = 10,
):
    """Converts a .doc/.ppt file to a .docx/.pptx file using the libreoffice CLI.

    The first conversion in each process runs LibreOffice once for profile setup before
    converting the file, even for a single-file batch. Each conversion uses a separate copy
    of that template so concurrent calls cannot share a running LibreOffice instance.

    Settings in the default LibreOffice profile -- macro security, font replacements, locale,
    user-installed extensions -- do not apply, because every conversion uses a copy of the
    template. That is deliberate: it keeps conversions reproducible and independent of whatever
    the user has configured.

    Parameters
    ----------
    input_filename: str
        The name of the .doc file to convert to .docx
    output_directory: str
        The output directory for the convert .docx file
    target_format: str
        The desired output format
    target_filter: str
        The output filter name to use when converting. See references below
        for details.
    wait_for_soffice_ready_time_out: int
        How long to retry when soffice produces no stdout, in seconds.

    References
    ----------
    https://stackoverflow.com/questions/52277264/convert-doc-to-docx-using-soffice-not-working
    https://git.libreoffice.org/core/+/refs/heads/master/filter/source/config/fragments/filters

    """
    if target_filter is not None:
        target_format = f"{target_format}:{target_filter}"
    # NOTE(robinson) - In the future can also include win32com client as a fallback for windows
    # users who do not have LibreOffice installed
    # ref: https://stackoverflow.com/questions/38468442/
    #       multiple-doc-to-docx-file-conversion-using-python
    # -- the initialized profile is only ever read, so concurrent copies of it are safe.
    # -- LibreOffice writes to this call's copy only.
    profile_path = _initialized_profile()
    with TemporaryDirectory(
        prefix="unstructured-soffice-", ignore_cleanup_errors=True
    ) as profile_directory:
        shutil.copytree(profile_path, profile_directory, dirs_exist_ok=True)
        profile_uri = Path(profile_directory).resolve().as_uri()
        command = [
            "soffice",
            f"-env:UserInstallation={profile_uri}",
            "--headless",
            "--convert-to",
            target_format,
            "--outdir",
            output_directory,
            input_filename,
        ]
        output = _run_soffice(command)
        # A direct soffice.bin launch can request a normal restart on first profile use.
        # The LibreOffice launcher normally handles EXITHELPER_NORMAL_RESTART (81).
        if output.returncode == 81:
            output = _run_soffice(command)
        message = _decode_soffice_output(output.stdout)
        deadline = monotonic() + wait_for_soffice_ready_time_out
        # On macOS a failed conversion may exit successfully with no stdout.
        while not message and monotonic() < deadline:
            sleep(0.1)
            output = _run_soffice(command)
            message = _decode_soffice_output(output.stdout)

    logger.info(message)
    if output.returncode != 0 or message == "":
        logger.error(
            "soffice failed to convert to format %s with code %i", target_format, output.returncode
        )
        logger.error(_decode_soffice_output(output.stderr))


def exactly_one(**kwargs: Any) -> None:
    """
    Verify arguments; exactly one of all keyword arguments must not be None.

    Example:
        >>> exactly_one(filename=filename, file=file, text=text, url=url)
    """
    if sum([(arg is not None and arg != "") for arg in kwargs.values()]) != 1:
        names = list(kwargs.keys())
        if len(names) > 1:
            message = f"Exactly one of {', '.join(names[:-1])} and {names[-1]} must be specified."
        else:
            message = f"{names[0]} must be specified."
        raise ValueError(message)


_T = TypeVar("_T")


def rewind_if_spooled(file: _T) -> _T:
    """Rewind `file` to read position 0 when it is a `SpooledTemporaryFile`, without copying it.

    Note that `file` does not need to be IO[bytes]. It can be `None` or `bytes` and this function
    will not complain. A spool is read in place, so a rolled-over upload stays disk-backed.
    """
    if isinstance(file, SpooledTemporaryFile):
        file.seek(0)

    # -- return `file` unchanged otherwise --
    return file


def copy_file_to_stream(file: bytes | IO[bytes], destination: IO[bytes]) -> None:
    """Copy bytes or the remaining stream to a destination with at most 1 MiB per read.

    Streams remain open and their cursors advance; the caller owns rewind and cleanup.
    """
    if isinstance(file, bytes):
        destination.write(file)
    else:
        shutil.copyfileobj(file, destination, length=1024 * 1024)


def convert_to_bytes(file: bytes | IO[bytes]) -> bytes:
    """Extract the bytes from `file` without preventing it from being read again later.

    As a convenience to simplify client code, also returns `file` unchanged if it is already bytes.
    """
    if isinstance(file, bytes):
        return file

    if isinstance(file, BytesIO):
        return file.getvalue()

    if (
        isinstance(file, (TextIOWrapper, BufferedReader))
        and isinstance(getattr(file, "name", None), (str, bytes, os.PathLike))
        and file.seekable()
    ):
        # -- a stream's path can be replaced, removed, or relative to an old cwd;
        # -- read the open handle and preserve the caller's position instead --
        # -- flush pending writes without seeking the wrapper; iteration can disable
        # -- its tell(), and seeking it would discard decoded read-ahead --
        if isinstance(file, TextIOWrapper) and file.writable():
            file.flush()
        source = file.buffer if isinstance(file, TextIOWrapper) else file
        position = source.tell()
        try:
            source.seek(0)
            return source.read()
        finally:
            source.seek(position)

    if callable(getattr(file, "read", None)) and callable(getattr(file, "seek", None)):
        # -- a pipe or socket cannot be rewound, so its remaining content is read once --
        if callable(seekable := getattr(file, "seekable", None)) and not seekable():
            if isinstance(file, TextIOWrapper):
                # -- the wrapper may already hold decoded text read ahead from the pipe --
                return file.read().encode(file.encoding, file.errors)
            return file.read()
        # -- a text file is read as bytes through its binary buffer --
        source = file.buffer if isinstance(file, TextIOWrapper) else file
        file.seek(0)
        f_bytes = source.read()
        file.seek(0)
        return f_bytes

    raise ValueError("Invalid file-like object type")


def contains_emoji(s: str) -> bool:
    """
    Check if the input string contains any emoji characters.

    Parameters:
    - s (str): The input string to check.

    Returns:
    - bool: True if the string contains any emoji, False otherwise.
    """

    return bool(emoji.emoji_count(s))


def get_page_image_metadata(page: PageLayout) -> dict[str, Any]:
    """Retrieve image metadata and coordinate system from a page."""

    image = getattr(page, "image", None)
    image_metadata = getattr(page, "image_metadata", None)

    if image:
        image_format = image.format
        image_width = image.width
        image_height = image.height
    elif image_metadata:
        image_format = image_metadata.get("format")
        image_width = image_metadata.get("width")
        image_height = image_metadata.get("height")
    else:
        image_format = None
        image_width = None
        image_height = None

    return {
        "format": image_format,
        "width": image_width,
        "height": image_height,
    }


def ocr_data_to_elements(
    ocr_data: list["LayoutElement"],
    image_size: tuple[int | float, int | float],
    common_metadata: Optional[ElementMetadata] = None,
    infer_list_items: bool = True,
    source_format: Optional[str] = None,
) -> list[Element]:
    """Convert OCR layout data into `unstructured` elements with associated metadata."""

    image_width, image_height = image_size
    coordinate_system = PixelSpace(width=image_width, height=image_height)
    elements: list[Element] = []
    for layout_element in ocr_data:
        normalized = normalize_layout_element(
            layout_element,
            coordinate_system=coordinate_system,
            infer_list_items=infer_list_items,
            source_format=source_format if source_format else "html",
        )
        # -- an inferred ``List`` becomes one ``ListItem`` per item, so normalize can return
        # -- several elements for a single layout element --
        normalized_elements = normalized if isinstance(normalized, list) else [normalized]
        for element in normalized_elements:
            if common_metadata:
                element.metadata.update(common_metadata)
            elements.append(element)

    return elements
