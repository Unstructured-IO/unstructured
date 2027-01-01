from __future__ import annotations

import re
from typing import Any, Iterable, Iterator, Mapping, Sequence, Type, TypeVar

from bs4 import BeautifulSoup, Comment, Tag

from unstructured.documents import elements, ontology
from unstructured.documents.html_sanitization import sanitize_attributes
from unstructured.documents.mappings import (
    CSS_CLASS_TO_ELEMENT_TYPE_MAP,
    HTML_TAG_AND_CSS_NAME_TO_ELEMENT_TYPE_MAP,
    HTML_TAG_TO_DEFAULT_ELEMENT_TYPE_MAP,
    ONTOLOGY_CLASS_TO_UNSTRUCTURED_ELEMENT_TYPE,
)
from unstructured.partition.common.metadata import (
    HEADING_TAGS,
    category_depth_from_html_tag,
)

T = TypeVar("T")

RECURSION_LIMIT = 50
# -- the values of any CSS property, and of `all`, which sets them all --
CSS_WIDE_VALUES = frozenset(
    ("inherit", "initial", "unset", "revert", "revert-layer", "revert-rule")
)
# -- the one-word values of the CSS `display` property that a current browser accepts --
CSS_DISPLAY_RE = re.compile(
    r"none|contents|block|flow(-root)?|list-item|math|(inline-)?(table|flex|grid(-lanes)?)"
    r"|inline(-block)?|ruby(-(base|text)(-container)?)?|-webkit-(inline-)?(box|flex)"
    r"|table-(caption|cell|(column|row)(-group)?|(footer|header)-group)"
)
# -- The words that the longer values combine, in any order, by the role they have: (o)uter display,
# -- (f)low, other (i)nner display and (l)ist item. So `inline flow-root list-item` is "flo". --
CSS_DISPLAY_ROLES = {
    **dict.fromkeys(("block", "inline"), "o"),
    **dict.fromkeys(("flow", "flow-root"), "f"),
    **dict.fromkeys(("table", "flex", "grid", "grid-lanes", "ruby", "math"), "i"),
    "list-item": "l",
}
CSS_DISPLAY_COMBINATIONS = ("fo", "io", "lo", "fl", "flo")
# -- a function whose result is not known here, so a value that has one does not count as hidden --
CSS_SUBSTITUTION_RE = re.compile(r"var|env|attr|if|--.+")
# -- More than the longest word, name or value above has, once its escapes are resolved. What is
# -- longer is cut, because it cannot be one of them. --
CSS_MAX_LENGTH = 40
# -- The parts of a `style` attribute. A comment counts as white space. A string also ends at a line
# -- break, and what is not closed runs to the end. Each part matches however it ends, also with a
# -- lone backslash, and never backtracks. Otherwise the text after it would be read again from
# -- every `url(`, which is slow in a long attribute. --
CSS_TOKEN_RE = re.compile(
    r"""(?P<space>(?:[ \t\n]|/\*(?:[^*]|\*(?!/))*+(?:\*/|\Z))++)
    |(?P<text>
        "(?:[^"\\\n]|\\.)*+(?:"|(?=\n)|\\?\Z)
        |'(?:[^'\\\n]|\\.)*+(?:'|(?=\n)|\\?\Z)
        |url\([ \t\n]*+(?!["'])(?:[^)\\]|\\.)*+(?:\)|\\?\Z)
    )
    |(?P<word>(?:[\w-]|\\(?:[0-9a-f]{1,6}[ \t\n]?|[^0-9a-f\n]))++)
    |.""",
    re.DOTALL | re.IGNORECASE | re.VERBOSE,
)
CSS_ESCAPE_RE = re.compile(r"\\(?:([0-9a-f]{1,6})[ \t\n]?|(.))", re.IGNORECASE | re.DOTALL)
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# -- The tags in which MathML and SVG can hold HTML again, and the ones that end a formula or a
# -- drawing when they come up in it. See "integration point" in the HTML specification. --
HTML_INTEGRATION_POINTS = {
    "math": frozenset(("mi", "mo", "mn", "ms", "mtext")),
    "svg": frozenset(("foreignobject", "desc", "title")),
}
HTML_BREAKOUT_TAGS = frozenset(
    (
        *("b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl", "dt", "em"),
        *("embed", "h1", "h2", "h3", "h4", "h5", "h6", "head", "hr", "i", "img", "li", "listing"),
        *("menu", "meta", "nobr", "ol", "p", "pre", "ruby", "s", "small", "span", "strong"),
        *("strike", "sub", "sup", "table", "tt", "u", "ul", "var"),
    )
)
HTML_FONT_BREAKOUT_ATTRIBUTES = ("color", "face", "size")
STRIKETHROUGH_TAGS = ("s", "strike", "del")


def ontology_to_unstructured_elements(
    ontology_element: ontology.OntologyElement,
    parent_id: str | None = None,
    page_number: int | None = None,
    depth: int = 0,
    filename: str | None = None,
    add_img_alt_text: bool = True,
) -> list[elements.Element]:
    """
    Converts an OntologyElement object to a list of unstructured Element objects.

    To preserve the structure of the ontology, the function is recursive
    and the tree structure is represented in flatten list by the parent_id
    attribute in the metadata of each Element object.
    To preserve all the attributes of the ontology element, the HTML code
    is injected to unstructured Element in ElementMetadata.text_as_html attribute.

    For Layout elements, the function creates an empty Text Element (with the
    HTML code injected the same way).

    TODO (Pluto): Better way would be to have special Element type in Unstructured

    Args:
        ontology_element (OntologyElement): The ontology element to be converted.
        parent_id (str, optional): The ID of the parent element. Defaults to None.
        page_number (int, optional): The page number of the element. Defaults to None.
        depth (int, optional): The depth of the element in the hierarchy. Defaults to 0.
        filename (str, optional): The name of the file the element comes from. Defaults to None.
        add_img_alt_text (bool): Whether to include the alternative text of images
                                            in the output. Defaults to True.
    Returns:
        list[Element]: A list of unstructured Element objects.

    Note on `category_depth` and `parent_id` (ML-1328):
        `category_depth` is derived from the element's HTML *heading level* (h1 -> 0, h2 -> 1, ...)
        via the shared `category_depth_from_html_tag` helper, NOT from DOM/recursion nesting depth.
        This keeps the v2 (ontology) parser consistent with the v1 parser and with the documented
        metadata contract, and makes depth independent of layout (e.g. multi-column pages no longer
        bump every element's depth).

        `parent_id` is left to the metadata layer, like every other partitioner. Layout/container
        elements (Page, Column, ...) keep their tree parent so the physical layout structure is
        preserved; content elements are emitted with ``parent_id=None``. The `@apply_metadata`
        decorator that wraps `partition_html` then runs `set_element_hierarchy`, which fills each
        content element's heading-based parent (a subsection's parent becomes its enclosing heading)
        from the heading-level `category_depth` and skips the containers that already have a parent.
        Both production callers -- `partition_html` and the VLM partitioner -- go through that
        decorator, so this converter does not run `set_element_hierarchy` itself.
    """
    # -- The worker carries each element's DOM-nesting depth alongside it (used only to decide
    # -- inline merging); strip those depths here so the public output is plain Elements. --
    elements_with_depth = _ontology_to_unstructured_elements(
        ontology_element,
        parent_id=parent_id,
        page_number=page_number,
        depth=depth,
        filename=filename,
        add_img_alt_text=add_img_alt_text,
    )
    return [element for element, _nesting_depth in elements_with_depth]


def _ontology_to_unstructured_elements(
    ontology_element: ontology.OntologyElement,
    parent_id: str | None = None,
    page_number: int | None = None,
    depth: int = 0,
    filename: str | None = None,
    add_img_alt_text: bool = True,
) -> list[tuple[elements.Element, int]]:
    """Recursive worker for `ontology_to_unstructured_elements`.

    Builds the flat element list with layout-container `parent_id` set to the tree parent and
    content `parent_id` left as ``None`` -- the `@apply_metadata` decorator on `partition_html`
    fills in content elements' heading-based `parent_id` via `set_element_hierarchy`.

    Each element is returned paired with its DOM-nesting `depth`. That depth is recursion-local
    bookkeeping consumed only by `combine_inline_elements` (to gate inline merging by tree level);
    it is deliberately NOT stored on the element or its `ElementMetadata`, and the public wrapper
    discards it.
    """
    elements_to_return: list[tuple[elements.Element, int]] = []
    if ontology_element.elementType == ontology.ElementTypeEnum.layout and depth <= RECURSION_LIMIT:
        if page_number is None and isinstance(ontology_element, ontology.Page):
            page_number = ontology_element.page_number

        if not isinstance(ontology_element, ontology.Document):
            # -- Layout/container element (Page, Column, ...). Keep its tree `parent_id` so the
            # -- physical layout structure is preserved, and leave `category_depth` unset -- a
            # -- container is not a heading. --
            container_element = elements.Text(
                text="",
                element_id=ontology_element.id,
                detection_origin="vlm_partitioner",
                metadata=elements.ElementMetadata(
                    parent_id=parent_id,
                    text_as_html=ontology_element.to_html(add_children=False),
                    page_number=page_number,
                    category_depth=None,
                    filename=filename,
                ),
            )
            # -- pair the container with its DOM-nesting depth, used only to decide inline merging;
            # -- `category_depth` now carries heading level, not nesting, so it can't be reused. --
            elements_to_return += [(container_element, depth)]
        children: list[tuple[elements.Element, int]] = []
        for child in ontology_element.children:
            child = _ontology_to_unstructured_elements(
                child,
                parent_id=ontology_element.id,
                page_number=page_number,
                depth=0 if isinstance(ontology_element, ontology.Document) else depth + 1,
                filename=filename,
                add_img_alt_text=add_img_alt_text,
            )
            children += child

        combined_children = combine_inline_elements(children)
        elements_to_return += combined_children
    else:
        element_class: type[elements.Element] = ONTOLOGY_CLASS_TO_UNSTRUCTURED_ELEMENT_TYPE[
            ontology_element.__class__
        ]
        html_code_of_ontology_element = ontology_element.to_html()
        element_text = ontology_element.to_text(add_img_alt_text=add_img_alt_text)

        # -- `category_depth` from heading level (not nesting depth); see function docstring. --
        category_depth = category_depth_from_html_tag(
            element_class,
            ontology_element.html_tag_name,
        )

        unstructured_element = element_class(
            text=element_text,  # type: ignore
            element_id=ontology_element.id,
            detection_origin="vlm_partitioner",
            metadata=elements.ElementMetadata(
                # -- `parent_id` left unset; `@apply_metadata` runs `set_element_hierarchy` to
                # -- assign a heading-based parent (see the docstring). --
                parent_id=None,
                text_as_html=html_code_of_ontology_element,
                page_number=page_number,
                category_depth=category_depth,
                filename=filename,
            ),
        )
        elements_to_return = [(unstructured_element, depth)]

    return elements_to_return


def combine_inline_elements(
    elements_with_depth: list[tuple[elements.Element, int]],
) -> list[tuple[elements.Element, int]]:
    """
    Combines consecutive inline elements into a single element. Inline elements
    can be also combined with text elements.

    Combined elements contains multiple HTML tags together eg.
    {
        'text': "Text from element 1 Text from element 2",
        'metadata': {
            'text_as_html': "<p>Text from element 1</p><a>Text from element 2</a>"
        }
    }

    Each element is paired with its DOM-nesting depth; merging is only allowed between elements at
    the same depth. Depth equality is checked here; the HTML content rule is
    `_element_html_is_inline_mergeable` (both combined are `can_unstructured_elements_be_merged`).
    The depth travels with the element rather than being stored on it.

    Args:
        elements_with_depth (list[tuple[Element, int]]): (element, nesting-depth) pairs to combine.

    Returns:
        list[tuple[Element, int]]: The combined (element, nesting-depth) pairs.
    """
    result_elements: list[tuple[elements.Element, int]] = []

    def _close_run(run: tuple[elements.Element, int], texts: list[str], htmls: list[str]) -> None:
        # Write the accumulated run back to its base element in one shot. Appending on every
        # merge was O(n^2): attribute targets get no in-place-concat optimization, and the merge
        # check re-parsed the growing text_as_html each time. A lone (unmerged) element is left
        # untouched, matching the previous behavior. See ML-1713.
        element = run[0]
        if len(texts) > 1:
            element.text = " ".join(texts)
            element.metadata.text_as_html = "".join(htmls)
        result_elements.append(run)

    current: tuple[elements.Element, int] | None = None
    # Mergeability depends only on an element's own HTML, so it is parsed at most once and
    # cached. `None` means "not yet computed" -- HTML is only parsed for a same-depth adjacency,
    # so mismatched-depth (and lone) elements never touch BeautifulSoup, as before ML-1713.
    current_mergeable: bool | None = None
    text_parts: list[str] = []
    html_parts: list[str] = []
    for nxt in elements_with_depth:
        next_element, next_depth = nxt

        if current is None:
            current, current_mergeable = nxt, None
            text_parts, html_parts = [next_element.text], [next_element.metadata.text_as_html]
            continue

        _, current_depth = current
        next_mergeable: bool | None = None
        if current_depth == next_depth:
            if current_mergeable is None:
                current_mergeable = _element_html_is_inline_mergeable(current[0])
            if current_mergeable:
                next_mergeable = _element_html_is_inline_mergeable(next_element)
                if next_mergeable:
                    text_parts.append(next_element.text)
                    html_parts.append(next_element.metadata.text_as_html)
                    continue

        _close_run(current, text_parts, html_parts)
        # Carry next's known mergeability so it is never re-parsed as the new current.
        current, current_mergeable = nxt, next_mergeable
        text_parts, html_parts = [next_element.text], [next_element.metadata.text_as_html]

    if current is not None:
        _close_run(current, text_parts, html_parts)

    return result_elements


def _element_html_is_inline_mergeable(element: elements.Element) -> bool:
    """Whether an element's own top-level HTML tags are all childless inline or text tags.

    Parses only the element's own ``text_as_html``. `combine_inline_elements` computes this
    once per element, so a growing merged run is never re-parsed -- re-parsing the accumulated
    run each step made merging O(n^2) (ML-1713)."""
    html = element.metadata.text_as_html
    if not isinstance(html, str):
        # No HTML to classify (e.g. text_as_html defaults to None) -> not mergeable. The
        # element is left untouched, as before this became a per-element check.
        return False
    html_tags = BeautifulSoup(html, "html.parser").find_all(recursive=False)
    ontology_elements = [parse_html_to_ontology_element(html_tag) for html_tag in html_tags]
    for ontology_element in ontology_elements:
        if ontology_element.children:
            return False
        if not (is_inline_element(ontology_element) or is_text_element(ontology_element)):
            return False
    return True


def can_unstructured_elements_be_merged(
    current_element: elements.Element,
    next_element: elements.Element,
    *,
    current_depth: int,
    next_depth: int,
) -> bool:
    """
    Elements can be merged when:
    - They are on the same level in the HTML tree
    - Neither of them has children
    - All elements are inline elements or text element
    """
    # NOTE(ML-1328): "same level in the HTML tree" is the DOM-nesting depth, passed in alongside
    # each element. It used to live on `category_depth`, but that field now carries heading level,
    # so it can no longer be used as the nesting signal here.
    if current_depth != next_depth:
        return False

    # Requiring both elements' tags to be childless inline/text is equivalent to checking the
    # union of their tags, but keeps each element's HTML parsed independently.
    return _element_html_is_inline_mergeable(current_element) and _element_html_is_inline_mergeable(
        next_element
    )


def is_text_element(ontology_element: ontology.OntologyElement) -> bool:
    """Categories or classes that we want to combine with inline text"""

    text_classes = [
        ontology.NarrativeText,
        ontology.Quote,
        ontology.Paragraph,
        ontology.Footnote,
        ontology.FootnoteReference,
        ontology.Citation,
        ontology.Bibliography,
        ontology.Glossary,
    ]
    text_categories = [ontology.ElementTypeEnum.metadata]

    if any(isinstance(ontology_element, class_) for class_ in text_classes):
        return True

    return any(ontology_element.elementType == category for category in text_categories)


def is_inline_element(ontology_element: ontology.OntologyElement) -> bool:
    """Categories or classes that we want to combine with text elements"""

    inline_classes = [ontology.Hyperlink]
    inline_categories = [
        ontology.ElementTypeEnum.specialized_text,
        ontology.ElementTypeEnum.annotation,
    ]

    if any(isinstance(ontology_element, class_) for class_ in inline_classes):
        return True

    return any(ontology_element.elementType == category for category in inline_categories)


def unstructured_elements_to_ontology(
    unstructured_elements: Sequence[elements.Element],
) -> ontology.OntologyElement:
    """
    Converts a sequence of unstructured Element objects to an OntologyElement object.

    The function caches the elements in a dictionary and each element is assigned to its parent.
    At the end the root element is popped from the dictionary and returned.

    Such approach comes with limitations:
        - The parent element has to be in the list before the child element

    Args:
        unstructured_elements (Sequence[Element]): The sequence of unstructured Element objects.

    Returns:
        OntologyElement: The converted OntologyElement object.
    """
    if not unstructured_elements:
        # -- empty input -> empty Document; avoid an IndexError dereferencing element[0] --
        return ontology.Document(
            additional_attributes={"id": ontology.OntologyElement.generate_unique_id()}
        )

    root_element_id = unstructured_elements[0].metadata.parent_id

    if root_element_id is None:
        root_element_id = ontology.OntologyElement.generate_unique_id()
        unstructured_elements[0].metadata.parent_id = root_element_id

    root_element = ontology.Document(additional_attributes={"id": root_element_id})

    # NOTE(ML-1328): Tree reconstruction is driven by the *layout-container* elements (Page,
    # Column, Section, ...), which retain their tree `parent_id`. Content-element `parent_id` is no
    # longer the tree parent -- it is the heading-based parent assigned by `set_element_hierarchy`
    # -- so it must NOT be used to rebuild the layout tree. Instead, each content element is nested
    # in the innermost open layout container, tracked with a stack keyed on the containers' own
    # (tree) `parent_id`. This is independent of document content `parent_id` and reproduces the
    # original layout nesting exactly.
    container_stack: list[tuple[str, ontology.OntologyElement]] = [(root_element_id, root_element)]

    for element in unstructured_elements:
        # -- an element with no HTML payload carries nothing to rebuild the tree from;
        # -- skip it per-element rather than letting BeautifulSoup(None) abort the whole
        # -- reconstruction (e.g. mixed/partially-stripped element streams). --
        if not element.metadata.text_as_html:
            continue
        html_as_tags = BeautifulSoup(element.metadata.text_as_html, "html.parser").find_all(
            recursive=False
        )
        for html_as_tag in html_as_tags:
            ontology_element = parse_html_to_ontology_element(html_as_tag, serialized=True)

            is_layout_container = ontology_element.elementType == ontology.ElementTypeEnum.layout
            if is_layout_container:
                # -- pop back to this container's tree parent, then attach + open it. Only pop if
                # -- that parent is actually open on the stack; a `parent_id` matching no open
                # -- container (e.g. malformed/reordered input that violates the documented
                # -- parent-before-child precondition) must not pop past valid ancestors to root --
                # -- which would mis-nest later content. In that case attach to the current
                # -- innermost container instead, preserving document order and losing nothing. --
                # -- a container with no `parent_id` is a top-level container -> attach at root --
                parent_id = element.metadata.parent_id or root_element_id
                if any(container_id == parent_id for container_id, _ in container_stack):
                    while len(container_stack) > 1 and container_stack[-1][0] != parent_id:
                        container_stack.pop()
                container_stack[-1][1].children.append(ontology_element)
                container_stack.append((element.id, ontology_element))
            else:
                # -- content nests in the innermost currently-open layout container --
                container_stack[-1][1].children.append(ontology_element)

    return root_element


def parse_html_to_ontology(
    html_code: str,
    *,
    skip_headers_and_footers: bool = False,
    skip_strikethrough: bool = False,
    skip_hidden_content: bool = False,
) -> ontology.OntologyElement:
    """
    Parses the given HTML code and converts it into an Element object.

    Args:
        html_code (str): The HTML code to be parsed.
            Parsing HTML will start from <div class="Page">.
            HTML comments (`<!-- ... -->`) are not page content and are removed first.
        skip_headers_and_footers (bool): Whether to remove `<header>` and `<footer>` tags, with
            their contents, before parsing. Defaults to False.
        skip_strikethrough (bool): Whether to remove `<s>`, `<strike>` and `<del>` tags and their
            contents before parsing. Defaults to False.
        skip_hidden_content (bool): Whether to remove tags that are not displayed, with their
            contents, before parsing. See `is_hidden()`. Defaults to False.
    Returns:
        OntologyElement: The parsed Element object, or an empty Document when a skipped tag
            contained the only page root.

    Raises:
        ValueError: If the HTML has no <body class="Document"> or <div class="Page"> element.
    """
    original_html_code = html_code
    skipped_tags = []
    if skip_headers_and_footers:
        skipped_tags.extend(["header", "footer"])
    if skip_strikethrough:
        skipped_tags.extend(STRIKETHROUGH_TAGS)
    # -- this goes first because the others keep the last one of a repeated `style` attribute --
    if skip_hidden_content:
        html_code = remove_hidden_tags_from_html_content(html_code)
    if skipped_tags:
        html_code = remove_tags_from_html_content(html_code, skipped_tags)
    html_code = remove_empty_divs_from_html_content(html_code)
    html_code = remove_empty_tags_from_html_content(html_code)
    soup = BeautifulSoup(html_code, "html.parser")
    document = _find_page_root(soup)

    if not document:
        # -- the page was inside a skipped tag, so nothing is left to parse --
        if (skipped_tags or skip_hidden_content) and _find_page_root(
            BeautifulSoup(original_html_code, "html.parser")
        ):
            return ontology.Document(
                additional_attributes={"id": ontology.OntologyElement.generate_unique_id()}
            )
        raise ValueError(
            "No <body class='Document'> or <div class='Page'> element found in the HTML."
        )

    document_element = parse_html_to_ontology_element(document)
    return document_element


def _find_page_root(soup: BeautifulSoup) -> Tag | None:
    """The `<body class="Document">` or, without one, the first `<div class="Page">`."""
    return soup.find("body", class_="Document") or soup.find("div", class_="Page")


def remove_headers_and_footers_from_html_content(html_content: str) -> str:
    """Remove `<header>` and `<footer>` tags with their contents.

    This goes by the HTML tag. The ontology class can differ from it, as in
    `<header class="Letterhead">` or `<p class="Header">`, and a wrapper can be collapsed into a
    single text element that no longer shows which tags it held.
    """
    return remove_tags_from_html_content(html_content, ["header", "footer"])


def remove_tags_from_html_content(
    html_content: str, tags: Sequence[str], *, keep_first_attribute: bool = False
) -> str:
    """Remove selected subtrees before their text and HTML are folded into other elements.

    When a tag repeats an attribute, the last one is kept. `keep_first_attribute` keeps the first
    one, as a browser does, which `is_hidden()` needs when it reads the result.
    """
    soup = BeautifulSoup(
        html_content,
        "html.parser",
        on_duplicate_attribute="ignore" if keep_first_attribute else None,
    )
    matches = soup.find_all(tags)
    if not matches:
        return html_content

    for tag in matches:
        # -- a nested one is already gone with the tag that contained it --
        if tag.decomposed:
            continue
        parent = tag.parent if tag.name in STRIKETHROUGH_TAGS else None
        tag.decompose()
        # -- A struck link can also be written as <a><s>...</s></a>. Keep links that
        # -- still have text or a child such as an image. --
        if parent and parent.name == "a" and not parent.find() and not parent.get_text(strip=True):
            parent.decompose()
    return str(soup)


def remove_hidden_tags_from_html_content(html_content: str) -> str:
    """Remove the tags that are not displayed, with their contents."""

    def on_duplicate_attribute(attributes: dict[str, Any], name: str, value: str) -> None:
        # -- A browser keeps the first one, which decides what is hidden. For the rest, such as the
        # -- `class` of a page, keep the last one like the other passes over this HTML. --
        if name not in ("style", "hidden"):
            attributes[name] = value

    soup = BeautifulSoup(html_content, "html.parser", on_duplicate_attribute=on_duplicate_attribute)
    if not _remove_hidden_bs4_tags(soup):
        return html_content
    return str(soup)


def _remove_hidden_bs4_tags(soup: BeautifulSoup) -> bool:
    """Remove hidden tags from `soup` in one depth-tracked pass without listing all tags."""
    removed = False
    pending: list[Tag] = []
    for tag in iter_hidden(_iter_bs4_tags(soup, pending)):
        removed = True
        pending.append(tag)
    return removed


def _iter_bs4_tags(
    soup: BeautifulSoup, to_decompose: list[Tag]
) -> Iterator[tuple[int, Tag, str, Mapping[str, Any]]]:
    """Yield tags in document order with their depth, decomposing hidden subtrees on exit."""
    stack: list[tuple[int, Any, Tag | None]] = [
        (0, soup.contents[0] if soup.contents else None, None)
    ]
    while stack:
        depth, node, closing = stack[-1]
        if node is None:
            stack.pop()
            if closing is not None:
                closing.decompose()
            continue
        stack[-1] = (depth, node.next_sibling, closing)
        if not isinstance(node, Tag):
            continue
        yield depth, node, node.name, node.attrs
        hide = bool(to_decompose)
        if hide:
            to_decompose.clear()
        if node.contents:
            # -- decompose after walking the subtree so a breakout inside it still takes effect --
            stack.append((depth + 1, node.contents[0], node if hide else None))
        elif hide:
            node.decompose()


def iter_hidden(nodes: Iterable[tuple[int, T, str, Mapping[str, Any]]]) -> Iterator[T]:
    """The elements that are hidden by their own attributes. See `is_hidden()`.

    Args:
        nodes: Every element of a document in document order, each with its depth (0 for top-level
            elements), its lowercase tag name and its attributes.
    """
    # -- Active foreign language ("", "math" or "svg") for the children at each depth. Entry
    # -- `depth` is the language inherited from the parent, so leaving a subtree releases it. --
    languages = [""]
    for depth, element, tag_name, attributes in nodes:
        del languages[depth + 1 :]
        language = languages[depth]
        if language and _breaks_out_of_foreign_content(tag_name, attributes):
            # -- In HTML parsing, a breakout tag closes every open foreign ancestor up to the
            # -- nearest HTML element or integration point, so later siblings are HTML too. --
            for i in range(depth, 0, -1):
                if not languages[i]:
                    break
                languages[i] = ""
            language = ""
        elif not language and tag_name in HTML_INTEGRATION_POINTS:
            language = tag_name

        child_language = language
        if language and (
            tag_name in HTML_INTEGRATION_POINTS[language]
            or (
                language == "math"
                and tag_name == "annotation-xml"
                and (attributes.get("encoding") or "").translate(ASCII_LOWER)
                in ("text/html", "application/xhtml+xml")
            )
        ):
            child_language = ""
        languages.append(child_language)

        if is_hidden(tag_name, attributes, is_foreign=bool(language)):
            yield element


def _breaks_out_of_foreign_content(tag_name: str, attributes: Mapping[str, Any]) -> bool:
    """True when an HTML start tag ends an enclosing MathML or SVG subtree in HTML parsing."""
    if tag_name in HTML_BREAKOUT_TAGS:
        return True
    return tag_name == "font" and any(attr in attributes for attr in HTML_FONT_BREAKOUT_ATTRIBUTES)


def is_hidden(tag_name: str, attributes: Mapping[str, Any], *, is_foreign: bool = False) -> bool:
    """True when a tag's own attributes keep it, and everything in it, from being displayed.

    That is an inline `display: none`, or the `hidden` attribute without an inline `display` that
    overrides it. `<html>` and `<body>` never count, because a page that hides one of them shows it
    again with a script. Neither does `hidden="until-found"`, which is for text that the reader can
    open or search for, like that of a closed `<details>`. `hidden` is an HTML attribute, without
    effect on the MathML and SVG tags of a formula or a drawing (`is_foreign`).
    """
    if tag_name in ("html", "body"):
        return False
    if display := _inline_display(attributes.get("style") or ""):
        return display == "none"
    if "hidden" not in attributes or is_foreign:
        return False
    return (attributes["hidden"] or "").translate(ASCII_LOWER) != "until-found"


def _inline_display(style: str) -> str:
    """The value of `display` in a `style` attribute, or an empty string when it has none."""
    display, is_important = "", False
    for name, *rest in _iter_css_declarations(style):
        if name not in ("display", "all") or not rest:
            continue
        value, *priority = rest
        # -- a browser ignores a declaration that is not valid --
        is_valid = (
            value in CSS_WIDE_VALUES
            or value == "var()"
            or (name == "display" and _is_css_display(value))
        )
        if not is_valid or priority not in ([], ["important"]):
            continue
        # -- the last one wins, unless only an earlier one is `!important` --
        if priority or not is_important:
            # -- These two go back to what the `hidden` attribute says. `revert` does not: browsers
            # -- apply that attribute as a style of the author, and `revert` undoes those too. --
            display = "" if value in ("revert-layer", "revert-rule") else value
            is_important = bool(priority)
    return display


def _is_css_display(value: str) -> bool:
    words = value.split(" ")
    if len(words) == 1:
        return CSS_DISPLAY_RE.fullmatch(value) is not None
    if len(words) > 3:
        return False
    roles = sorted(CSS_DISPLAY_ROLES.get(word, "?") for word in words)
    return "".join(roles) in CSS_DISPLAY_COMBINATIONS


def _iter_css_declarations(style: str) -> Iterator[list[str]]:
    """The declarations of a `style` attribute, each as its name, its value and its priority.

    They are lowercase, with one space between words. A `;`, `:` or `!` only counts outside a
    string, a comment, a `url()`, an escape and a pair of brackets, whose contents are left out. A
    value that has a CSS function like `var()` anywhere is just "var()".

    The attribute can be long and written to do harm, so only one short declaration is kept at a
    time.
    """
    parts, closers, word = [""], bytearray(), ""
    style = style.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    for match in CSS_TOKEN_RE.finditer(style):
        kind, previous_word, word = match.lastgroup, word, ""
        if kind == "word":
            # -- an escape takes up to 8 characters --
            end = min(match.end(), match.start() + 8 * CSS_MAX_LENGTH)
            token = word = _unescape_css(style[match.start() : end]).translate(ASCII_LOWER)
        else:
            token = {"space": " ", "text": '""'}.get(kind or "") or match.group()

        if token == "(" and CSS_SUBSTITUTION_RE.fullmatch(previous_word):
            parts[-1] = "var()"
        elif not closers:
            if token == ";":
                yield [part.strip(" ") for part in parts]
                parts = [""]
                continue
            if token == (":" if len(parts) == 1 else "!"):
                # -- a fourth part already makes it not valid --
                if len(parts) < 4:
                    parts.append("")
                continue
            if parts[-1] != "var()" and len(parts[-1]) < CSS_MAX_LENGTH:
                parts[-1] += token

        if token in ("(", "[", "{"):
            closers.append(ord({"(": ")", "[": "]", "{": "}"}[token]))
        elif closers and token == chr(closers[-1]):
            closers.pop()
    yield [part.strip(" ") for part in parts]


def _unescape_css(word: str) -> str:
    """A CSS word with escapes like `n\\6f ne` resolved."""

    def unescape(match: re.Match[str]) -> str:
        code = int(match[1], 16) if match[1] else ord(match[2])
        char = chr(code) if 0 < code <= 0x10FFFF else ""
        # -- an escaped space or bracket is a character like any other, and in no known word --
        return char if re.fullmatch(r"[\w-]", char) else "\ufffd"

    return CSS_ESCAPE_RE.sub(unescape, word)


def remove_empty_divs_from_html_content(html_content: str) -> str:
    """Unwrap `<div>` tags without attributes and drop HTML comments while re-serializing.

    Comments are not page content. They are skipped when the tree is written back out rather
    than extracted from it, which takes one pass and leaves the siblings untouched.
    """
    soup = BeautifulSoup(html_content, "html.parser")
    divs = soup.find_all("div")
    for div in reversed(divs):
        if not div.attrs:
            div.unwrap()
    return soup.decode(
        iterator=(node for node in soup.descendants if not isinstance(node, Comment))
    )


def remove_empty_tags_from_html_content(html_content: str) -> str:
    soup = BeautifulSoup(html_content, "html.parser")

    def is_empty(tag):
        # Remove only specific tags, omit self-closing ones
        if tag.name not in (*HEADING_TAGS, "p", "span", "div"):
            return False

        if tag.find():
            return False

        if tag.attrs:
            return False

        return bool(not tag.get_text(strip=True))

    def remove_empty_tags(soup):
        for tag in soup.find_all():
            if is_empty(tag):
                tag.decompose()

    remove_empty_tags(soup)

    return str(soup)


def parse_html_to_ontology_element(
    soup: Tag, recursion_depth: int = 1, *, serialized: bool = False
) -> ontology.OntologyElement:
    """
    Converts a BeautifulSoup Tag object into an OntologyElement object. This function is recursive.
    First tries to recognize a class from Unstructured Ontology, then if class is matched tries
    to go deeper inside HTML tree. The recursive parsing is ended if the class is not recognized or
    there are no HTML Tags inside HTML - just text. Then it is parsed to
    Paragraph or UncategorizedText object.

    Args:
        soup (Tag): The BeautifulSoup Tag object to be converted.
        recursion_depth (int): Flag to control limit of recursion depth.
    Returns:
        OntologyElement: The converted OntologyElement object.
    """
    ontology_html_tag, ontology_class = extract_tag_and_ontology_class_from_tag(soup)
    escaped_attrs = get_sanitized_attributes(soup, tag_name=ontology_html_tag)

    if soup.name == "br":  # Note(Pluto) should it be <br class="UncategorizedText">?
        return ontology.Paragraph(
            text="",
            css_class_name=None,
            html_tag_name="br",
            additional_attributes=escaped_attrs,
        )

    has_tag_children = any(isinstance(content, Tag) for content in soup.contents)
    has_children = (
        (ontology_class != ontology.UncategorizedText)
        and has_tag_children
        or ontology_class().elementType == ontology.ElementTypeEnum.layout
    )
    should_unwrap_html = has_children and recursion_depth <= RECURSION_LIMIT

    if should_unwrap_html:
        text = ""
        children = []
        for child in soup.children:
            if not str(child).strip():
                continue
            if isinstance(child, Tag):
                child_element = parse_html_to_ontology_element(
                    child, recursion_depth=recursion_depth + 1, serialized=serialized
                )
            else:
                child_element = ontology.Paragraph(text=str(child).strip())
                child_element._text_is_html = False
            children.append(child_element)
    else:
        text = "\n".join(str(content).strip() for content in soup.contents).strip()
        children = []

    stored_plain = escaped_attrs.pop("data-unstructured-plain-text", None)
    output_element = ontology_class(
        text=text,
        children=children,
        html_tag_name=ontology_html_tag,
        additional_attributes=escaped_attrs,
    )
    output_element._text_is_html = serialized and stored_plain is None
    # BeautifulSoup keeps raw markup in script and style nodes, unlike ordinary text.
    if soup.name in ("script", "style"):
        output_element._text_is_html = True
    if serialized and isinstance(stored_plain, str):
        output_element._plain_text = (text, stored_plain)
    elif has_tag_children and not should_unwrap_html:
        # Keep the original markup for export and derive the visible text separately.
        from html import escape

        markup = "\n".join(
            str(content).strip() if isinstance(content, Tag) else escape(str(content).strip())
            for content in soup.contents
        )
        plain = BeautifulSoup(markup, "html.parser").get_text().strip()
        output_element._plain_text = (text, plain)
    # TODO (Pluto): <input class="FormFieldValue"/> requires being wrapped in <label> tags
    return output_element


def extract_tag_and_ontology_class_from_tag(
    soup: Tag,
) -> tuple[str, Type[ontology.OntologyElement]]:
    """
    Extracts the HTML tag and corresponding ontology class
    from a BeautifulSoup Tag object. The CSS class is prioritized over
    the HTML tag. If not recognized soup.name and UnstructuredText is returned.

    Args:
        soup (Tag): The BeautifulSoup Tag object to extract information from.

    Returns:
        tuple: A tuple containing the HTML tag (str) and the ontology class (Type[OntologyElement]).
    """
    html_tag, element_class = None, None

    # Scenario 1: Valid Ontology Element
    if soup.attrs.get("class"):
        html_tag, element_class = (
            soup.name,
            HTML_TAG_AND_CSS_NAME_TO_ELEMENT_TYPE_MAP.get((soup.name, soup.attrs["class"][0])),
        )

    # Scenario 2: HTML tag incorrect, CSS class correct
    # Fallback to css name selector and overwrite html tag
    if (
        not element_class
        and soup.attrs.get("class")
        and soup.attrs["class"][0] in CSS_CLASS_TO_ELEMENT_TYPE_MAP
    ):
        element_class = CSS_CLASS_TO_ELEMENT_TYPE_MAP.get(soup.attrs["class"][0])
        html_tag = element_class().allowed_tags[0]

    # Scenario 3: <input> elements, handled explicitly based on their 'type' attribute
    if not element_class and soup.name == "input":
        input_type = (str(soup.get("type")) or "").lower()
        if input_type == "checkbox":
            element_class = ontology.Checkbox
        elif input_type == "radio":
            element_class = ontology.RadioButton
        else:
            # Any other input (including missing type or text/number/etc.) is considered
            # a generic form field value.
            element_class = ontology.FormFieldValue
        html_tag = "input"

    # Scenario 4: CSS class incorrect, but HTML tag correct and exclusive in ontology
    if not element_class and soup.name in HTML_TAG_TO_DEFAULT_ELEMENT_TYPE_MAP:
        html_tag, element_class = soup.name, HTML_TAG_TO_DEFAULT_ELEMENT_TYPE_MAP[soup.name]

    # Scenario 5: CSS class incorrect, HTML tag incorrect
    # Fallback to default UncategorizedText
    if not element_class:
        # TODO (Pluto): Sometimes we could infer that from parent type and soup.name
        #  e.g. parent=FormField soup.name=input -> element=FormFieldInput

        html_tag = "span"
        element_class = ontology.UncategorizedText

    # Scenario 6: UncategorizedText has image and no text
    # Typically, this happens with a span or div tag with an image inside
    if element_class == ontology.UncategorizedText and soup.find("img") and not soup.text.strip():
        element_class = ontology.Image

    return html_tag, element_class


def get_sanitized_attributes(soup: Tag, tag_name: str | None = None) -> dict[str, str | list[str]]:
    """
    Sanitizes the attributes of a BeautifulSoup Tag object for the ontology.

    Drops event-handler (``on*``) attributes and URL attributes with unsafe
    schemes (``javascript:`` / ``vbscript:`` / non-image ``data:``) so an
    ontology element never carries a dangerous attribute in the first place.

    Values are intentionally left un-escaped: HTML-escaping is done exactly once,
    at emit time, in ``OntologyElement.to_html`` (see
    ``unstructured.documents.html_sanitization``). Escaping here as well would
    double-encode entities (e.g. ``&`` -> ``&amp;amp;``).

    Args:
        soup (Tag): The BeautifulSoup Tag object whose attributes to sanitize.
        tag_name: The ontology tag that will be emitted for this element.

    Returns:
        dict: A dictionary with the safe subset of attributes.
    """
    # -- BeautifulSoup stores multi-valued HTML attributes (e.g. `rel`, `headers`) as lists;
    # -- join them before sanitization so downstream helpers see standard HTML strings. --
    attributes: dict[str, object] = {
        key: " ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else value
        for key, value in soup.attrs.items()
    }
    return sanitize_attributes(attributes, tag_name=tag_name)  # type: ignore[return-value]


# -- Backwards-compatible alias; the previous name implied it html-escaped, which
# -- it no longer does (escaping moved to emit time). --
get_escaped_attributes = get_sanitized_attributes
