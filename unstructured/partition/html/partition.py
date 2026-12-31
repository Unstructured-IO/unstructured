# pyright: reportPrivateUsage=false

"""Provides `partition_html()."""

from __future__ import annotations

import os
from functools import cached_property
from itertools import islice
from typing import IO, Any, Callable, Iterator, List, Literal, Mapping, Optional, cast

from lxml import etree

from unstructured.chunking import add_chunking_strategy
from unstructured.documents.elements import Element, ElementType
from unstructured.file_utils.encoding import read_response_text, read_txt_file
from unstructured.file_utils.model import FileType
from unstructured.logger import logger
from unstructured.partition.common.metadata import apply_metadata, get_last_modified_date
from unstructured.partition.html.parser import (
    Flow,
    Math,
    close_implied_ruby_ends,
    create_html_parser,
    iter_elements_with_list_item_depths,
)
from unstructured.partition.html.transformations import (
    STRIKETHROUGH_TAGS,
    iter_hidden,
    ontology_to_unstructured_elements,
    parse_html_to_ontology,
    remove_tags_from_html_content,
)
from unstructured.safe_http import safe_get
from unstructured.telemetry import partition_runtime_telemetry
from unstructured.utils import is_temp_file_path


@partition_runtime_telemetry("html")
@apply_metadata(FileType.HTML)
@add_chunking_strategy
def partition_html(
    filename: Optional[str] = None,
    *,
    file: Optional[IO[bytes]] = None,
    text: Optional[str] = None,
    encoding: Optional[str] = None,
    url: Optional[str] = None,
    headers: dict[str, str] = {},
    ssl_verify: bool = True,
    skip_headers_and_footers: bool = False,
    skip_strikethrough: bool = False,
    skip_hidden_content: bool = False,
    detection_origin: Optional[str] = None,
    html_parser_version: Literal["v1", "v2"] = "v1",
    image_alt_mode: Optional[Literal["to_text"]] = "to_text",
    extract_image_block_to_payload: bool = False,
    extract_image_block_types: Optional[list[str]] = None,
    languages: Optional[list[str]] = None,
    detect_language_per_element: bool = False,
    language_fallback: Optional[Callable[[str], Optional[list[str]]]] = None,
    **kwargs: Any,
) -> list[Element]:
    """Partitions an HTML document into its constituent elements.

    HTML source parameters
    ----------------------
    The HTML to be partitioned can be specified four different ways:

    filename
        A string defining the target filename path.
    file
        A file-like object using "r" mode --> open(filename, "r").
    text
        The string representation of the HTML document.
    url
        The URL of a webpage to parse. Only for URLs that return an HTML document.
    headers
        The HTTP headers to be used in the HTTP request when `url` is specified.
    ssl_verify
        If the URL parameter is set, determines whether or not SSL verification is performed
        on the HTTP request.
    encoding
        The source encoding for filename, file, or URL bytes. When None, local files use
        best-effort detection, and URLs use the charset in the response's Content-Type header.
        A response that declares no charset is read as UTF-8 when it is valid UTF-8, otherwise in
        the encoding the page names in a <meta> tag or XML declaration when it is valid in that
        encoding, and otherwise as ISO-8859-1. An explicit encoding is decoded strictly and is
        never replaced by an automatic guess.
    skip_headers_and_footers
        If True, ignores any content that is within <header> or <footer> tags
    skip_strikethrough
        If True, omit the contents of <s>, <strike> and <del> tags before extracting text
        and metadata. CSS styles are not evaluated. Defaults to False. The v1 parser always
        omits <del> content.
    skip_hidden_content
        If True, omit elements that the page does not display: those with an inline
        `display: none` style or the `hidden` attribute. They can hold text meant for the reader,
        such as a closed tab, and also outdated drafts, email preview text or instructions written
        for an LLM. `hidden="until-found"` is kept, because the reader can open that text or
        search for it. Stylesheets are not evaluated, so an element that one of them hides is kept,
        and one that it shows again is omitted. An element whose `display` has a CSS function such
        as `var()` is kept too, because its result is not known. Other ways to hide text, such as
        `visibility`, `opacity` or its color, are not evaluated either, so this is not a complete
        defense against prompt injection. An unclosed hidden tag can take the text after it along,
        up to the end of the element that contains it. Defaults to False.

    html_parser_version (Literal['v1', 'v2']):
        The version of the HTML parser to use. The default is 'v1'. For 'v2' the parser will
        use the ontology schema to parse the HTML document.
        For trusted documents only, set `UNSTRUCTURED_HTML_HUGE_TREE=1` to relax the v1
        parser's depth and size limits for all documents processed in that environment.
        Element extraction is still subject to Python's recursion limit.

    image_alt_mode (Literal['to_text']):
        When set 'to_text', the v2 parser will include the alternative text of images in the output.

    languages
        The languages present in the document. Use ``["auto"]`` to detect; use ``[""]`` to disable.
    detect_language_per_element
        Detect language per element instead of at the document level.
    language_fallback
        Optional callable for short text; called with the text, return ISO 639-3 codes or None.
        Called only when ``languages`` contains "auto"; explicit languages are kept for short text.
    """
    # -- parser rejects an empty str, nip that edge-case in the bud here --
    if text is not None and text.strip() == "" and not file and not filename and not url:
        return []

    opts = HtmlPartitionerOptions(
        file_path=filename,
        file=file,
        text=text,
        encoding=encoding,
        url=url,
        headers=headers,
        ssl_verify=ssl_verify,
        skip_headers_and_footers=skip_headers_and_footers,
        skip_strikethrough=skip_strikethrough,
        skip_hidden_content=skip_hidden_content,
        detection_origin=detection_origin,
        html_parser_version=html_parser_version,
        image_alt_mode=image_alt_mode,
        extract_image_block_types=extract_image_block_types,
        extract_image_block_to_payload=extract_image_block_to_payload,
    )

    return list(_HtmlPartitioner.iter_elements(opts))


class HtmlPartitionerOptions:
    """Encapsulates partitioning option validation, computation, and application of defaults."""

    def __init__(
        self,
        *,
        file_path: str | None,
        file: IO[bytes] | None,
        text: str | None,
        encoding: str | None,
        url: str | None,
        headers: dict[str, str],
        ssl_verify: bool,
        skip_headers_and_footers: bool,
        detection_origin: str | None,
        skip_strikethrough: bool = False,
        skip_hidden_content: bool = False,
        html_parser_version: Literal["v1", "v2"] = "v1",
        image_alt_mode: Optional[Literal["to_text"]] = "to_text",
        extract_image_block_types: Optional[list[str]] = None,
        extract_image_block_to_payload: bool = False,
    ):
        self._file_path = file_path
        self._file = file
        self._text = text
        self._encoding = encoding
        self._url = url
        self._headers = headers
        self._ssl_verify = ssl_verify
        self._skip_headers_and_footers = skip_headers_and_footers
        self._skip_strikethrough = skip_strikethrough
        self._skip_hidden_content = skip_hidden_content
        self._detection_origin = detection_origin
        self._html_parser_version = html_parser_version
        self._image_alt_mode = image_alt_mode
        self._extract_image_block_types = extract_image_block_types
        self._extract_image_block_to_payload = extract_image_block_to_payload

    @cached_property
    def detection_origin(self) -> str | None:
        """Trace of initial partitioner to be included in metadata for debugging purposes."""
        return self._detection_origin

    @cached_property
    def html_text(self) -> str:
        """The HTML document as a string, loaded from wherever the caller specified."""
        if self._file_path:
            return read_txt_file(filename=self._file_path, encoding=self._encoding)[1]

        if self._file:
            return read_txt_file(file=self._file, encoding=self._encoding)[1]

        if self._text:
            return str(self._text)

        if self._url:
            response = safe_get(self._url, headers=self._headers, verify=self._ssl_verify)
            if not response.ok:
                raise ValueError(
                    f"Error status code on GET of provided URL: {response.status_code}"
                )
            content_type = response.headers.get("Content-Type", "")
            if content_type.partition(",")[0].partition(";")[0].strip().lower() != "text/html":
                raise ValueError(f"Expected content type text/html. Got {content_type}.")

            return read_response_text(response, encoding=self._encoding, is_html=True)

        raise ValueError("Exactly one of filename, file, text, or url must be specified.")

    @cached_property
    def last_modified(self) -> str | None:
        """The best last-modified date available, None if no sources are available."""
        return (
            None
            if not self._file_path or is_temp_file_path(self._file_path)
            else get_last_modified_date(self._file_path)
        )

    @cached_property
    def skip_headers_and_footers(self) -> bool:
        """When True, elements located within a header or footer are pruned."""
        return self._skip_headers_and_footers

    @cached_property
    def skip_strikethrough(self) -> bool:
        """Whether to omit content explicitly marked as struck through."""
        return self._skip_strikethrough

    @cached_property
    def skip_hidden_content(self) -> bool:
        """Whether to omit elements that the page does not display."""
        return self._skip_hidden_content

    @cached_property
    def html_parser_version(self) -> Literal["v1", "v2"]:
        """When html_parser_version=='v2', HTML elements follow ontology schema."""
        return self._html_parser_version

    @cached_property
    def add_img_alt_text(self) -> bool:
        """When True, the alternative text of images is included in the output."""
        return self._image_alt_mode == "to_text"


class _HtmlPartitioner:
    """Partition HTML document into document-elements."""

    def __init__(self, opts: HtmlPartitionerOptions):
        self._opts = opts

    def _should_include_image_base64(self, element: Element) -> bool:
        """Determines if an image_base64 element should be included in the output."""
        return (
            element.category == ElementType.IMAGE
            and self._opts._extract_image_block_to_payload
            and self._opts._extract_image_block_types is not None
            and "Image" in self._opts._extract_image_block_types
        )

    @classmethod
    def iter_elements(cls, opts: HtmlPartitionerOptions) -> Iterator[Element]:
        """Partition HTML document provided by `opts` into document-elements."""
        yield from cls(opts)._iter_elements()

    def _iter_elements(self) -> Iterator[Element]:
        """Generated document-elements (e.g. Title, NarrativeText, etc.) parsed from document.

        Elements appear in document order.
        """
        # -- handle empty or whitespace-only HTML content --
        html_text = self._opts.html_text
        if not html_text or html_text.strip() == "":
            return

        elements_iter = (
            iter_elements_with_list_item_depths(self._iter_v1_elements())
            if self._opts.html_parser_version == "v1"
            else self._from_ontology
        )

        for e in elements_iter:
            e.metadata.last_modified = self._opts.last_modified
            e.metadata.detection_origin = self._opts.detection_origin

            # -- remove <image_base64> if not requested --
            if not self._should_include_image_base64(e):
                e.metadata.image_base64 = None
                e.metadata.image_mime_type = None
            yield e

    def _iter_v1_elements(self) -> Iterator[Element]:
        try:
            # -- `_main` walks a `<main>` to see whether it yields anything, so a recursion
            # -- error during that walk has to get the same nesting-depth note as the parse. --
            root = self._main
            yield from root.iter_elements()
        except RecursionError as exc:
            exc.add_note(
                "HTML element traversal reached Python's recursion limit. Check nesting depth."
            )
            raise

    @cached_property
    def _main(self) -> Flow:
        """The root HTML element."""
        # NOTE(scanny) - get `html_text` first so any encoding error raised is not confused with a
        # recoverable parsing error.
        html_text = self._opts.html_text

        # -- lxml implicitly closes <s> and <strike> at a <p>, leaving struck paragraphs
        # -- outside the tag. Remove the subtrees before lxml can move their contents. --
        if self._opts.skip_strikethrough:
            html_text = remove_tags_from_html_content(
                html_text,
                STRIKETHROUGH_TAGS,
                keep_first_attribute=self._opts.skip_hidden_content,
            )

        huge_tree = os.environ.get("UNSTRUCTURED_HTML_HUGE_TREE", "").lower() in (
            "1",
            "true",
            "yes",
        )
        parser = create_html_parser(huge_tree=huge_tree)

        # NOTE(scanny) - `lxml` will not parse a `str` that includes an XML encoding declaration
        # and will raise the following error:
        #     ValueError: Unicode strings with encoding declaration are not supported. ...
        # This is not valid HTML (would be in XHTML), but Chrome accepts it so we work around it
        # by UTF-8 encoding the str bytes and parsing those.
        try:
            root = etree.fromstring(html_text, parser)
        except ValueError:
            root = etree.fromstring(html_text.encode("utf-8"), parser)

        # -- a document of only comments or processing instructions parses to no root; treat it
        # -- like an empty document so it partitions to no elements
        if root is None:
            root = etree.fromstring("<html><body></body></html>", parser)

        if any(
            entry.message.startswith("Excessive depth in document") for entry in parser.error_log
        ):
            message = "HTML exceeded the parser's depth limit. Extracted content may be incomplete."
            if not huge_tree:
                message += " For trusted inputs only, you can set UNSTRUCTURED_HTML_HUGE_TREE=1."
            logger.warning(message)

        # -- remove what the page does not display before anything below chooses which content to
        # -- keep: the MathML or the visual rendering of a KaTeX formula, or a `<main>`. The parser
        # -- makes tag names lowercase, so no tag of the page can be named "HIDDEN". Close the ruby
        # -- parts first, so that a hidden `<rt>` does not take the text after it along. --
        if self._opts.skip_hidden_content:
            close_implied_ruby_ends(root)
            _remove_hidden_elements(root)

        Math._normalize_katex(root)
        close_implied_ruby_ends(root)

        # -- remove a variety of HTML element types like <script> and <style> that we prefer not
        # -- to encounter while parsing. `<rt>` is a reading aid like furigana for ruby base text
        # -- and `<rp>` is its fallback parentheses.
        etree.strip_elements(
            root,
            ["del", "link", "meta", "noscript", "rp", "rt", "script", "style"],
            with_tail=False,
        )

        # -- remove <header> and <footer> tags if the caller doesn't want their contents --
        if self._opts.skip_headers_and_footers:
            etree.strip_elements(root, ["header", "footer"], with_tail=False)

        # -- jump to the core content if the document indicates where it is --
        if (main := root.find(".//main")) is not None and _flow_has_extractable_content(
            cast(Flow, main)
        ):
            return cast(Flow, main)
        if (body := root.find(".//body")) is not None:
            return cast(Flow, body)
        return cast(Flow, root)

    @cached_property
    def _from_ontology(self) -> List[Element]:
        """Convert an ontology elements represented in HTML to an ontology element."""
        html_text = self._opts.html_text

        # -- handle empty or whitespace-only HTML content --
        if not html_text or html_text.strip() == "":
            return []

        ontology = parse_html_to_ontology(
            html_text,
            skip_headers_and_footers=self._opts.skip_headers_and_footers,
            skip_strikethrough=self._opts.skip_strikethrough,
            skip_hidden_content=self._opts.skip_hidden_content,
        )
        unstructured_elements = ontology_to_unstructured_elements(
            ontology, add_img_alt_text=self._opts.add_img_alt_text
        )
        return unstructured_elements


def _remove_hidden_elements(root: etree._Element) -> None:
    """Remove elements hidden by their own attributes in one depth-tracked pass."""
    for element in iter_hidden(_iter_lxml_elements(root)):
        # -- `Math._latex` reads a formula from its TeX source. No page displays that, so
        # -- hiding it does not hide the formula. --
        if element.tag == "annotation" and [
            ancestor.tag for ancestor in islice(element.iterancestors(), 2)
        ] == ["semantics", "math"]:
            continue
        element.tag = "HIDDEN"
    etree.strip_elements(root, "HIDDEN", with_tail=False)


def _iter_lxml_elements(
    root: etree._Element,
) -> Iterator[tuple[int, etree._Element, str, Mapping[str, Any]]]:
    """Yield every element in document order with its depth without keeping sibling proxies."""
    depth = 0
    for event, element in etree.iterwalk(root, events=("start", "end")):
        if event == "start":
            if isinstance(element.tag, str):
                yield depth, element, element.tag, element.attrib
            depth += 1
        else:
            depth -= 1


def _flow_has_extractable_content(node: Flow) -> bool:
    """True when parsing `node` would emit at least one document element.

    Raw text is not enough: tags such as `<nav>` and `<form>` are dropped by the HTML parser, so a
    `<main>` that holds only that text would otherwise hide the rest of the body.
    """
    return next(node.iter_elements(), None) is not None
