import logging
from abc import ABC
from bisect import bisect_left
from collections import defaultdict
from heapq import merge
from itertools import accumulate
from typing import Any, Optional, Union

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PageElement

from unstructured.documents.elements import CheckBox, Element, ElementType, TableChunk
from unstructured.documents.html_sanitization import is_data_url, sanitize_html_fragment

logger = logging.getLogger(__name__)

HTML_PARSER = "html.parser"
_TAGS_WITH_MORE_THAN_TEXT = frozenset(
    ["table", "img", "svg", "math", "audio", "video", "input", "select", "textarea", "button"]
)
_ATTRIBUTES_WITH_CONTENT = frozenset(["href", "id", "title", "datetime", "aria-label"])
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title></title>
</head>
<body>
</body>
</html>
"""

TABLE_BORDER_STYLE = "border: 1px solid black;"
TABLE_BORDER_COLLAPSE_STYLE = "border-collapse: collapse;"


class ElementHtml(ABC):
    element: Element
    children: list["ElementHtml"]
    _html_tag: str = "div"

    def __init__(self, element: Element, children: Optional[list["ElementHtml"]] = None):
        self.element = element
        self.children = children or []

    @property
    def html_tag(self) -> str:
        return self._html_tag

    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        return None

    def _inject_html_element_content(self, element_html: Tag, **kwargs: Any) -> None:
        element_html.string = self.element.text

    def get_text_as_html(self) -> Union[Tag, None]:
        if not self.element.metadata.text_as_html:
            return None
        element_html = BeautifulSoup(self.element.metadata.text_as_html or "", HTML_PARSER).find()
        if not isinstance(element_html, Tag):
            return None
        return element_html

    def _wrap_html_fragment(
        self,
        soup: BeautifulSoup,
        element_html: Tag,
        rendered_html: Tag,
        nodes: list[PageElement],
        content_end: int,
    ) -> Tag:
        """Keep all fragment nodes around the rendered root without losing its children."""
        if not nodes:
            return rendered_html
        has_root_text = any(type(node) is NavigableString and node.strip() for node in nodes)
        if sum(isinstance(node, Tag) for node in nodes) == 1 and not has_root_text:
            return rendered_html
        if element_html.name == "li":
            # Keep sibling content in the item, before any nested lists.
            pivot = nodes.index(element_html)
            for node in reversed(nodes[:pivot]):
                element_html.insert(0, node)
            content_end += pivot
            for node in nodes[pivot + 1 :]:
                if isinstance(node, Tag) and node.name == "li":
                    element_html.append(node)
                else:
                    element_html.insert(content_end, node)
                    content_end += 1
            return rendered_html
        # Wrap the original tag in its rendered position, preserving type attributes and children.
        wrapper = soup.new_tag("div")
        element_html.wrap(wrapper)
        before_element = True
        for node in nodes:
            if node is element_html:
                before_element = False
            elif before_element:
                element_html.insert_before(node)
            else:
                wrapper.append(node)
        return wrapper if rendered_html is element_html else rendered_html

    def _get_children_html(self, soup: BeautifulSoup, element_html: Tag, **kwargs: Any) -> Tag:
        wrapper = soup.new_tag(name="div")
        wrapper.append(element_html)
        for child in self.children:
            child_html = child.get_html_element(_soup=soup, **kwargs)
            wrapper.append(child_html)
        return wrapper

    def get_html_element(self, **kwargs: Any) -> Tag:
        soup: Optional[BeautifulSoup] = kwargs.pop("_soup", None)
        if soup is None:
            soup = BeautifulSoup("", HTML_PARSER)

        element_html = self.get_text_as_html()
        if element_html is None:
            element_html = soup.new_tag(name=self.html_tag)
            self._inject_html_element_content(element_html, **kwargs)
        fragment = element_html.parent
        fragment_nodes = list(fragment.contents) if isinstance(fragment, BeautifulSoup) else []
        element_html["class"] = self.element.category
        element_html["id"] = self.element.id
        self._inject_html_element_attrs(element_html)
        content_end = len(element_html.contents)
        rendered_html = element_html
        if self.children:  # if element has children wrap it with a 'div' tag
            rendered_html = self._get_children_html(soup, element_html, **kwargs)
        return self._wrap_html_fragment(
            soup, element_html, rendered_html, fragment_nodes, content_end
        )

    def set_children(self, children: list["ElementHtml"]) -> None:
        self.children = children


class TitleElementHtml(ElementHtml):
    _html_tag = "h%d"

    @property
    def html_tag(self) -> str:
        # -- `category_depth` is zero-based (h1 -> 0, h2 -> 1, ...) and HTML stops at h6 --
        depth = self.element.metadata.category_depth or 0
        return self._html_tag % (min(max(depth, 0), 5) + 1)


class ImageElementHtml(ElementHtml):
    _html_tag = "img"

    def _inject_html_element_content(self, element_html: Tag, **kwargs: Any) -> None:
        exclude_binary_image_data = kwargs.get("exclude_binary_image_data", False)
        if self.element.metadata.image_base64 and not exclude_binary_image_data:
            image_mime_type = self.element.metadata.image_mime_type or "image/png"
            element_html["src"] = (
                f"data:{image_mime_type};base64,{self.element.metadata.image_base64}"
            )
        elif (image_url := self.element.metadata.image_url) and (
            not exclude_binary_image_data or not is_data_url(image_url)
        ):
            element_html["src"] = image_url
        element_html["alt"] = self.element.text


class TableElementHtml(ElementHtml):
    _html_tag = "table"

    def _inject_html_element_content(self, element_html: Tag, **kwargs: Any) -> None:
        # -- A table with no `text_as_html` carries only raw text. Wrap it in a
        # -- proper row/cell so the markup is valid; loose text placed directly in
        # -- a `<table>` is otherwise foster-parented out of the table by HTML5
        # -- parsers (e.g. the nh3 sanitization pass), leaving the table empty. --
        if not self.element.text:
            return
        soup = BeautifulSoup("", HTML_PARSER)
        tbody = soup.new_tag(name="tbody")
        row = soup.new_tag(name="tr")
        cell = soup.new_tag(name="td")
        cell.string = self.element.text
        row.append(cell)
        tbody.append(row)
        element_html.append(tbody)

    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["style"] = f"{TABLE_BORDER_STYLE} {TABLE_BORDER_COLLAPSE_STYLE}"
        for tag in element_html.find_all(["tr", "th", "td"]):
            tag["style"] = TABLE_BORDER_STYLE


class LinkElementHtml(ElementHtml):
    _html_tag = "a"

    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["href"] = self.element.metadata.url or ""


class TextElementHtml(ElementHtml):
    _html_tag = "p"


class CodeSnippetElementHtml(ElementHtml):
    """Render code as literal, preformatted content."""

    _html_tag = "pre"

    def _inject_html_element_content(self, element_html: Tag, **kwargs: Any) -> None:
        """Keep indentation and leading newlines inside a code child."""
        code_html = Tag(name="code")
        code_html.string = self.element.text
        element_html.append(code_html)


class UnorderedListElementHtml(ElementHtml):
    _html_tag = "ul"

    def _get_children_html(self, soup: BeautifulSoup, element_html: Tag, **kwargs: Any) -> Tag:
        for child in self.children:
            child_html = child.get_html_element(**kwargs)
            element_html.append(child_html)
        return element_html


class OrderedListElementHtml(UnorderedListElementHtml):
    _html_tag = "ol"


class ListItemElementHtml(UnorderedListElementHtml):
    _html_tag = "li"


class LabelElementHtml(ElementHtml):
    _html_tag = "label"


class FormElementHtml(ElementHtml):
    _html_tag = "form"


class InputElementHtml(ElementHtml):
    _html_tag = "input"


class CheckboxElementHtml(InputElementHtml):
    def get_text_as_html(self) -> Union[Tag, None]:
        """Reuse the first source tag only when it is an input.

        A CheckBox represents one control. A non-input root is replaced with a new input without
        changing the original ``text_as_html`` metadata or separately represented child elements.
        """
        element_html = super().get_text_as_html()
        if isinstance(self.element, CheckBox) and element_html is not None:
            # A single control must not bring along sibling nodes from its source fragment.
            return element_html.extract() if element_html.name == "input" else None
        return element_html

    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["type"] = "checkbox"
        if isinstance(self.element, CheckBox):
            element_html["type"] = self.element.control_type
            element_html["class"] = (
                "RadioButton" if self.element.control_type == "radio" else "Checkbox"
            )
            if self.element.checked is True:
                element_html["checked"] = "true"
            else:
                element_html.attrs.pop("checked", None)


class CheckboxCheckedElementHtml(InputElementHtml):
    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["type"] = "checkbox"
        element_html["checked"] = "true"


class RadioElementHtml(InputElementHtml):
    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["type"] = "radio"


class RadioCheckedElementHtml(InputElementHtml):
    def _inject_html_element_attrs(self, element_html: Tag) -> None:
        element_html["type"] = "radio"
        element_html["checked"] = "true"


def _is_not_replaceable_by_text(tag: Tag) -> bool:
    """True for a tag with content that is lost when only its text is exported."""
    return tag.name in _TAGS_WITH_MORE_THAN_TEXT or not _ATTRIBUTES_WITH_CONTENT.isdisjoint(
        tag.attrs
    )


class CompositeElementHtml(ElementHtml):
    """Render a chunk that combines several elements.

    `text_as_html` only covers the elements that have an HTML representation, usually a table. The
    text of the other elements in the chunk is only in `element.text`.
    """

    def get_text_as_html(self) -> Union[Tag, None]:
        fragment = BeautifulSoup(self.element.metadata.text_as_html or "", HTML_PARSER)
        tags = [node for node in fragment.contents if isinstance(node, Tag)]
        if not tags:
            return None

        text = _ParagraphText(self.element.text)
        tag_texts = [_without_whitespace(tag.get_text()) for tag in tags]
        tag_ends = list(accumulate(len(tag_text) for tag_text in tag_texts))

        # -- Each chunk of an oversized element has the HTML of the whole element. Export only the
        # -- text of the chunk then. When the text can't replace the HTML, because of a link or an
        # -- image for example, the first chunk keeps the HTML so nothing is lost.
        html_text = "".join(tag_texts)
        if self.element.metadata.is_continuation or self._is_first_chunk_replaceable_by_text(
            fragment, html_text, len(text.compact)
        ):
            return None

        # -- the HTML has all the text, and possibly some that is missing in the text --
        if text.compact in html_text:
            if len(tags) == 1:
                return tags[0].extract()
            wrapper = fragment.new_tag(name="div")
            wrapper.extend(tags)
            return wrapper

        wrapper = fragment.new_tag(name="div")
        position = 0
        i = 0
        while i < len(tags):
            match = text.find_paragraphs(html_text, tag_ends, i, position)
            next_i = i + 1
            if match is not None:
                start, end, next_i = match
                self._append_paragraphs(wrapper, text.between(position, start))
                position = end
            for tag in tags[i:next_i]:
                wrapper.append(tag)
            i = next_i
        self._append_paragraphs(wrapper, text.between(position, len(text.compact)))

        # -- the chunk is just the one table, no wrapper required --
        if len(wrapper.contents) == 1:
            return tags[0].extract()
        return wrapper

    def _is_first_chunk_replaceable_by_text(
        self, fragment: BeautifulSoup, html_text: str, text_length: int
    ) -> bool:
        """True when this is the first chunk of a split element that has nothing but text.

        Such a chunk can only be recognized by its `orig_elements`. `text_length` is the length of
        the chunk's text without whitespace.
        """
        if fragment.find(_is_not_replaceable_by_text) is not None:
            return False
        orig_texts = [
            _without_whitespace(e.text) for e in self.element.metadata.orig_elements or []
        ]
        return text_length < len(html_text) and any(
            len(orig) > text_length and html_text in orig for orig in orig_texts
        )

    @staticmethod
    def _append_paragraphs(wrapper: Tag, text: str) -> None:
        for paragraph in text.split("\n\n"):
            if paragraph.strip():
                paragraph_html = Tag(name="p")
                paragraph_html.string = paragraph.strip()
                wrapper.append(paragraph_html)


class _ParagraphText:
    """Text of a chunk, indexed to find whole paragraphs in it while ignoring whitespace.

    Whitespace is ignored because the text of a table separates its cells differently than its HTML
    does. Positions are offsets in `compact`, the text without whitespace.
    """

    def __init__(self, text: str):
        self._text = text
        self._offsets = [i for i, char in enumerate(text) if not char.isspace()]
        self.compact = "".join(text[i] for i in self._offsets)
        # -- positions where a paragraph starts, which is also where the one before it ends --
        self._starts = [
            position
            for position, offset in enumerate(self._offsets)
            if position == 0 or "\n\n" in text[self._offsets[position - 1] + 1 : offset]
        ]
        ends = [*self._starts[1:], len(self.compact)]
        self._ends = set(ends)
        self._starts_by_paragraph: dict[str, list[int]] = defaultdict(list)
        for start, end in zip(self._starts, ends):
            self._starts_by_paragraph[self.compact[start:end]].append(start)
        self._paragraph_lengths = {len(paragraph) for paragraph in self._starts_by_paragraph}

    def between(self, start: int, end: int) -> str:
        if start >= end:
            return ""
        return self._text[self._offsets[start] : self._offsets[end - 1] + 1]

    def find_paragraphs(
        self, html_text: str, tag_ends: list[int], first: int, position: int
    ) -> Optional[tuple[int, int, int]]:
        """Find the first paragraphs from `position` on that equal the tags from `first` on.

        `html_text` is the text of all tags without whitespace and `tag_ends` has the position in it
        where each tag ends. As few tags as possible are used. Returns the start and end of the
        paragraphs, and the index of the tag after the last one used.
        """
        html_start = tag_ends[first - 1] if first else 0
        if html_start == tag_ends[first]:
            return None

        # -- a match has to begin with a whole paragraph, so only look where one of those is --
        candidates: list[list[int]] = []
        for length in self._paragraph_lengths:
            starts = self._starts_by_paragraph.get(html_text[html_start : html_start + length])
            if starts:
                candidates.append(starts[bisect_left(starts, position) :])

        for start in merge(*candidates):
            for i in range(first, len(tag_ends)):
                tag_start = tag_ends[i - 1] if i else 0
                end = start + tag_ends[i] - html_start
                if not self.compact.startswith(
                    html_text[tag_start : tag_ends[i]], start + tag_start - html_start
                ):
                    break
                if end in self._ends:
                    return start, end, i + 1
        return None


def _without_whitespace(text: str) -> str:
    return "".join(text.split())


LIST_ELEMENTS = [ElementType.LIST_ITEM, ElementType.LIST_ITEM_OTHER]

TYPE_TO_HTML_MAP = {
    ElementType.UNCATEGORIZED_TEXT: TextElementHtml,
    ElementType.TITLE: TitleElementHtml,
    ElementType.IMAGE: ImageElementHtml,
    ElementType.TABLE: TableElementHtml,
    TableChunk.category: TableElementHtml,
    ElementType.LINK: LinkElementHtml,
    ElementType.TEXT: TextElementHtml,
    ElementType.PARAGRAPH: TextElementHtml,
    ElementType.LIST: OrderedListElementHtml,
    ElementType.LIST_ITEM: ListItemElementHtml,
    ElementType.LIST_ITEM_OTHER: ListItemElementHtml,
    ElementType.FIELD_NAME: LabelElementHtml,
    ElementType.BULLETED_TEXT: ListItemElementHtml,
    ElementType.FORM: FormElementHtml,
    ElementType.CAPTION: TextElementHtml,
    ElementType.CHECKED: CheckboxCheckedElementHtml,
    ElementType.UNCHECKED: CheckboxElementHtml,
    ElementType.CHECK_BOX_CHECKED: CheckboxCheckedElementHtml,
    ElementType.CHECK_BOX_UNCHECKED: CheckboxElementHtml,
    ElementType.RADIO_BUTTON_CHECKED: RadioCheckedElementHtml,
    ElementType.RADIO_BUTTON_UNCHECKED: RadioElementHtml,
    ElementType.NARRATIVE_TEXT: TextElementHtml,
    ElementType.FIGURE_CAPTION: TextElementHtml,
    ElementType.VALUE: InputElementHtml,
    ElementType.ABSTRACT: ElementHtml,
    ElementType.THREADING: ElementHtml,
    ElementType.COMPOSITE_ELEMENT: CompositeElementHtml,
    ElementType.PICTURE: ElementHtml,
    ElementType.FIGURE: ElementHtml,
    ElementType.ADDRESS: ElementHtml,
    ElementType.EMAIL_ADDRESS: ElementHtml,
    ElementType.PAGE_BREAK: ElementHtml,
    ElementType.FORMULA: ElementHtml,
    ElementType.HEADER: ElementHtml,
    ElementType.HEADLINE: ElementHtml,
    ElementType.SUB_HEADLINE: ElementHtml,
    ElementType.PAGE_HEADER: ElementHtml,
    ElementType.SECTION_HEADER: ElementHtml,
    ElementType.FOOTER: ElementHtml,
    ElementType.FOOTNOTE: ElementHtml,
    ElementType.PAGE_FOOTER: ElementHtml,
    ElementType.PAGE_NUMBER: ElementHtml,
    ElementType.CODE_SNIPPET: CodeSnippetElementHtml,
    ElementType.FORM_KEYS_VALUES: ElementHtml,
    ElementType.DOCUMENT_DATA: ElementHtml,
}


def _group_element_children(children: list[ElementHtml]) -> list[ElementHtml]:
    grouped_children: list[ElementHtml] = []
    temp_group: list["ElementHtml"] = []
    prev_grouping = False
    for child in children:
        grouping = child.element.category in LIST_ELEMENTS
        if grouping:
            temp_group.append(child)
        elif prev_grouping:
            grouped_children.append(OrderedListElementHtml(Element(), temp_group))
            grouped_children.append(child)
            temp_group = []
        else:
            grouped_children.append(child)
        prev_grouping = grouping
    if temp_group:
        grouped_children.append(OrderedListElementHtml(Element(), temp_group))
    return grouped_children


def _elements_to_html_tags_by_parent(elements: list[ElementHtml]) -> list[ElementHtml]:
    """Build a renderable parent forest, retaining elements with missing or cyclic parents."""
    elements_by_id: dict[str, ElementHtml] = {}
    for element in elements:
        elements_by_id.setdefault(element.element.id, element)

    parents: dict[ElementHtml, ElementHtml | None] = {}
    for element in elements:
        parent_id = element.element.metadata.parent_id
        parents[element] = elements_by_id.get(parent_id) if parent_id is not None else None
    _break_parent_cycles(parents)

    parent_to_children_map: dict[ElementHtml, list[ElementHtml]] = defaultdict(list)
    missing_parent_ids: set[str] = set()
    for element, parent in parents.items():
        parent_id = element.element.metadata.parent_id
        if parent is not None:
            parent_to_children_map[parent].append(element)
        elif (
            parent_id is not None
            and parent_id not in elements_by_id
            and parent_id not in missing_parent_ids
        ):
            logger.warning(
                f"Parent element with id {parent_id} not found. Rendering children as roots."
            )
            missing_parent_ids.add(parent_id)
    for parent, children in parent_to_children_map.items():
        parent.set_children(_group_element_children(children))
    return [element for element in elements if parents[element] is None]


def _break_parent_cycles(parents: dict[ElementHtml, ElementHtml | None]) -> None:
    """Remove one render-time parent edge per cycle without changing source metadata."""
    resolved: set[ElementHtml] = set()
    for element in parents:
        path: set[ElementHtml] = set()
        current: ElementHtml | None = element
        while current is not None and current not in resolved:
            if current in path:
                parents[current] = None
                logger.warning(
                    f"Cycle in parent IDs at element {current.element.id}. Rendering it as a root."
                )
                break
            path.add(current)
            current = parents[current]
        resolved.update(path)


def _elements_to_html_tags(
    elements: list[Element], exclude_binary_image_data: bool = False
) -> list[Tag]:
    elements_html: list[ElementHtml] = []
    for element in elements:
        renderer = (
            CheckboxElementHtml
            if isinstance(element, CheckBox)
            else TYPE_TO_HTML_MAP.get(element.category, ElementHtml)
        )
        elements_html.append(renderer(element))
    elements_html = _elements_to_html_tags_by_parent(elements_html)
    if not elements_html:
        return []
    soup = BeautifulSoup("", HTML_PARSER)
    return [
        element_html.get_html_element(
            _soup=soup, exclude_binary_image_data=exclude_binary_image_data
        )
        for element_html in elements_html
    ]


def _elements_to_html_tags_by_page(
    elements: list[Element], exclude_binary_image_data: bool = False
) -> list[Tag]:
    soup = BeautifulSoup("", HTML_PARSER)
    pages_tags: list[Tag] = []
    grouped_elements = _group_all_elements_by_page(elements)
    for g_elements in grouped_elements:
        page = g_elements[0].metadata.page_number
        attrs = {} if page is None else {"data-page_number": page}
        page_html = soup.new_tag(name="div", attrs=attrs)
        elements_html = _elements_to_html_tags(g_elements, exclude_binary_image_data)
        for element_html in elements_html:
            page_html.append(element_html)
        pages_tags.append(page_html)
    return pages_tags


def _group_all_elements_by_page(elements: list[Element]) -> list[list[Element]]:
    """Group elements by page like `group_elements_by_page()`, but keep those without a page number.

    Many documents, like HTML, Markdown, email and plain text, have no page numbers. An element
    without one goes with the element before it. Those before the first page number, which is all of
    them in such a document, are a group of their own.
    """
    pages_dict: defaultdict[int | None, list[Element]] = defaultdict(list)

    page_number: int | None = None
    for element in elements:
        if element.metadata.page_number is not None:
            page_number = element.metadata.page_number
        pages_dict[page_number].append(element)

    return list(pages_dict.values())


def group_elements_by_page(
    unstructured_elements: list[Element],
) -> list[list[Element]]:
    pages_dict: defaultdict[int, list[Element]] = defaultdict(list)

    for element in unstructured_elements:
        page_number = element.metadata.page_number
        if page_number is None:
            logger.warning(f"Page number is not set for an element {element.id}. Skipping.")
            continue
        pages_dict[page_number].append(element)

    pages_list = list(pages_dict.values())
    return pages_list


def elements_to_html(
    elements: list[Element],
    exclude_binary_image_data: bool = False,
    no_group_by_page: bool = False,
) -> str:
    """Render elements as HTML, preserving literal image references subject to sanitization.

    Generated image sources prefer embedded bytes unless ``exclude_binary_image_data`` is True.
    Otherwise ``metadata.image_url`` supplies the source; the exclusion also suppresses ``data:``
    image URLs. Explicit ``text_as_html`` retains its existing precedence.

    Relative image URLs remain relative to the exported document, so moving the output can change
    which resource they identify. No source base is inferred from ``metadata.url``, filenames or
    directories; those fields do not capture redirects or an HTML ``<base href>``. Callers needing
    the same resource at another output location should supply absolute image URLs, or embedded
    image data when binary output is enabled. This also applies to local and mixed-source elements.

    Unless ``no_group_by_page`` is True, each page is a ``<div>`` with a ``data-page_number``
    attribute. An element without ``metadata.page_number`` is written to the page of the element
    before it, so ``partition_html()`` gives it that page number when it reads the output. Elements
    before the first page number are in a ``<div>`` without the attribute.
    """
    soup = BeautifulSoup(HTML_TEMPLATE, HTML_PARSER)
    if soup.body is None:
        raise ValueError("Body tag not found in the HTML template")
    elements_html = (
        _elements_to_html_tags(elements, exclude_binary_image_data)
        if no_group_by_page
        else _elements_to_html_tags_by_page(elements, exclude_binary_image_data)
    )
    # -- Defense-in-depth (GHSA-v5mq-3xhg-98m9): sanitize the assembled body content
    # -- through nh3 before returning. This neutralizes any dangerous markup that
    # -- survived into `text_as_html` as well as attributes injected here directly
    # -- (e.g. an `href` built from `metadata.url`). We sanitize the fragment and
    # -- reinsert it, since nh3 strips the surrounding <html>/<head>/<body> wrapper. --
    body_fragment = "".join(str(element_html) for element_html in elements_html)
    sanitized_fragment = sanitize_html_fragment(body_fragment)
    # -- materialize the parsed nodes before appending: `append` moves a node out
    # -- of the source soup's `.contents`, so iterating it live would skip nodes. --
    for element_html in list(BeautifulSoup(sanitized_fragment, HTML_PARSER).contents):
        soup.body.append(element_html)
    return soup.prettify()
