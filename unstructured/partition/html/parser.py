# pyright: reportPrivateUsage=false

"""Provides the HTML parser used by `partition_html()`.

The names "flow" and "phrasing" derive from the language of the HTML Standard.

PRINCIPLES

- _Elements are paragraphs._ Each paragraph in the HTML document should become a distinct element.
  In particular, a paragraph should not be split into two elements and an element should not
  contain more than one paragraph.

- _An empty paragraph is not an Element._ A paragraph which contains no text or contains only
  whitespace does not give rise to an Element (is skipped).

- _The browser rendering is the document._ The HTML "source-code" is not the document. The document
  is the way that HTML is rendered by a browser (Chrome for a first authority). This foundational
  principle gives rise to a few that are more specific.

- _Whitespace is normalized._ Whitespace used for formatting the HTML source is _normalized_ to a
  single space between text segments. More specifically:
  - Any leading or trailing space on a paragraph is removed.
  - All other runs of whitespace in the paragraph are reduced to a single space (" ").
  - Whitespace is never added where none existed in the HTML source.
  - Whitespace within a `<pre>` element is the exception and is not normalized. Its
    whitespace is preserved excepting a leading and/or trailing newline ("\n").

- _Block-items are paragraphs._ Visible content in HTML can be divided into _block-items_ and
  _phrasing content_ (aka. _inline content_).
  - As an example, a `<p>` element is a block item and a `<b>` element is phrasing.
  - A block item starts a new paragraph and so represents an Element boundary.
  - A phrasing item affects the appearance of a run of text within a paragraph, like making it
    bold or making it into a link.
  - Some elements can take either role, depending upon their ancestors and descendants.
  - The final authority for whether a particular element is displayed as a block or as inline
    "formatting" is the CSS. We do not attempt to interpret the CSS and assume the default role
    for each element.

Other background

- The parser's design is _recursive_, consistent with the recursive (tree) structure of HTML. The
  nodes of the tree are _HTML elements_. Unfortunately this naming sometimes conflicts with
  Unstructured _document-elements_. In the parser code the term "document-element" is used when
  there may be ambiguity.

- The parser is primarily composed of `lxml` Custom Element Classes. The gist is you write a class
  like `Anchor` and then tell the `lxml` parser that all `<a>` elements should be instantiated
  using the `Anchor` class. We also provide a default class for any elements that we haven't
  called out explicitly.

- _Anatomy of an HTML element._ Some basic terms are important to know to understand the domain
  language of the parser code. Consider this example:
  ```html
  <div>
    <p>Text <b>bold child</b> tail of child</p>
    tail of p
  </div>
  ```
  - An element can have _text_.
    - All visible content within an HTML document is the text (or tail) of some element.
    - The text of the `<p>` element (`p.text`) is "Text ".
    - Note the formatting whitespace is included.
  - An element can have _child elements_.
    - The `<p>` element (`p`) is a child of `div`.
    - `b` is a child of `p`.
  - An element can have a _tail_.
    - Whatever text follows an element, before the next element starts, is the tail of
      that element.
    - `b.tail` is `" tail of child"`. Note the included whitespace.
    - `p.tail` is `"\n    tail of p\n"`.
    - Tail text is _accessed_ via the element that precedes it but that element does not
      _influence_ its tail text. For example, "tail of child" does not appear in a bold
      typeface even though it is the tail of `b`.
"""

from __future__ import annotations

import html
import itertools
import re
from collections import defaultdict, deque
from functools import cached_property
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Sequence, cast
from urllib.parse import unquote

from lxml import etree
from typing_extensions import TypeAlias

from unstructured.cleaners.core import clean_bullets
from unstructured.documents.elements import (
    Address,
    CodeSnippet,
    Element,
    ElementMetadata,
    EmailAddress,
    FigureCaption,
    Image,
    ListItem,
    NarrativeText,
    Table,
    Text,
    Title,
)
from unstructured.partition.common.metadata import (
    category_depth_from_html_tag,
    set_element_hierarchy,
)
from unstructured.partition.text_type import (
    is_bulleted_text,
    is_email_address,
    is_possible_narrative_text,
    is_us_city_state_zip,
)

TEX_ENCODINGS = (
    "application/x-tex",
    "application/x-latex",
    "tex",
    "latex",
)
"""TeX/LaTeX annotation encodings recognized in MathML `<annotation>` elements.

The order is significant: more specific MIME-style encodings (`application/x-tex`,
`application/x-latex`) take priority over legacy shorthand values (`tex`, `latex`)
when multiple supported annotations are present.
"""


# ------------------------------------------------------------------------------------------------
# DOMAIN MODEL
# ------------------------------------------------------------------------------------------------


Annotation: TypeAlias = Mapping[str, Any]
"""A mapping with zero or more keywords, each represening a noted characteristic.

An annotation can be associated with a text segment or element. In general the keys and value-types
differ between the individual (text-segment) and consolidated (Element) forms.
"""


def _consolidate_annotations(annotations: Iterable[Annotation]) -> Annotation:
    """Combine individual text-segment annotations into an element-level annotation.

    Sequence is significant.
    """
    combined_annotations = cast(defaultdict[str, list[str]], defaultdict(list))
    for a in annotations:
        for k, v in a.items():
            if isinstance(v, list):
                combined_annotations[k].extend(cast(list[Any], v))
            else:
                combined_annotations[k].append(v)

    return MappingProxyType(dict(combined_annotations))


def _normalize_text(text: str) -> str:
    """`text` with normalized whitespace.

    - leading and trailing whitespace are removed
    - all whitespace segments within text (spacing between words) are reduced to a single space
      each.

    Produces the empty string when `text` contains only whitespace.
    """
    return " ".join(text.strip().split())


def _list_item_depth(node: etree._Element) -> int:
    """The number of list items `node` is in, counting `node` itself when it's a list item.

    A list item is an `<li>` or a `<dd>`. Counting list items rather than the lists that contain
    them gives an `<li>` outside any list depth 1, and gives a bulleted paragraph, like
    `<p>• text</p>`, the depth of the list item it's in. Only content outside every list item has
    depth 0.

    Content of a list nested in a list item, outside that list's own items, is one level deeper
    than the content of the list item itself. This includes a definition term, like the
    `<dt>• term</dt>` of a nested `<dl>`, and text placed directly in a nested `<ul>`. So only the
    list item's own content can be taken as one of its list items.
    """
    ancestors = list(node.iterancestors())
    depth = sum(1 for e in ancestors if e.tag in _LIST_ITEM_TAGS)
    if node.tag in _LIST_ITEM_TAGS:
        return depth + 1
    if depth:
        for e in [node, *ancestors]:
            if e.tag in _LIST_ITEM_TAGS:
                break
            if e.tag in _NESTED_LIST_TAGS:
                return depth + 1
    return depth


_LIST_ITEM_TAGS = ("li", "dd")
_NESTED_LIST_TAGS = ("dl", "dt", "menu", "ol", "ul")


def iter_elements_with_list_item_depths(elements: Iterable[Element]) -> Iterator[Element]:
    """Generate `elements` with the depth of each list item set from the list items containing it.

    Each list item is linked to the list item containing it while parsing, so its depth is one
    more than the depth of that list item, and a list item contained in no list item has depth 1.
    The depth from parsing counts the list items enclosing it, including ones that formed no
    `ListItem`, like an `<li>` with no text. The hierarchy rules, which can't tell where a list
    ends, would then link a deeper item to an item of an earlier list.

    A list item from bulleted text, like `<p>• text</p>`, is nested the same way, and outside
    every list item it has depth 1 too. At depth 0 the hierarchy rules would take it as the parent
    of the next list item, even of a separate list after it.

    So every list item not contained in a list item has depth 1, and a list item is only ever
    nested in a list item that contains it in the HTML.

    `elements` must be in document order, so a list item comes before the elements linked to it.
    """
    depths: dict[str, int] = {}
    for element in elements:
        if isinstance(element, ListItem):
            parent_id = element.metadata.parent_id
            parent_depth = depths.get(parent_id) if parent_id is not None else None
            depth = 1 if parent_depth is None else parent_depth + 1
            element.metadata.category_depth = depths[element.id] = depth
        yield element


class TextSegment(NamedTuple):
    """An annotated string from a Phrasing element.

    Annotations are for emphasis and for links. The text includes any leading, trailing, and
    inter-word whitespace, just as it occurred in the HTML. The text-segments for a paragraph are
    consolidated once the paragraph is fully parsed and whitespace it normalized at that time. It
    cannot be normalized prior to that without distoring or losing inter-word spacing.

    However, text within annotations, like the text of a link, is normalized since its full extents
    are known.
    """

    text: str
    annotation: Annotation


class RubyBaseTextSegment(TextSegment):
    """A text-segment from inside a `<ruby>`, which had a reading next to it."""


def _has_ruby_base_text(text_segments: Iterable[TextSegment]) -> bool:
    """True when any of `text_segments` is ruby base text other than whitespace."""
    return any(isinstance(ts, RubyBaseTextSegment) and ts.text.strip() for ts in text_segments)


Phrase: TypeAlias = Sequence[TextSegment]
"""Contiguous text-segments formed from text and contiguous phrasing.

These occur within a block element as the element text and contiguous phrasing or the tail and
contiguous phrasing. For example, there are two phrases in this div, one before and one after the
<p> child element:

    <div>
      Seagulls <b>gonna <i>come</i></b> and
      <p>Poke me in the coconut</p>
      And they <b>did</b>, they <i>did</i>
    </div>

The first is `div.text` and the phrasing (text and tail of phrasing elements) that follow it. A
phrase terminates at a block element (`<p>` in this case) or at the end of the enclosing block (the
`</div>` in this example).
"""


# ------------------------------------------------------------------------------------------------
# PHRASING ACCUMULATORS
# ------------------------------------------------------------------------------------------------


class _PhraseAccumulator:
    """Accumulates sequential `TextSegment`s making them available as iterable on flush().

    - The accumulator starts empty.
    - `.flush()` is a Phrase iterator and generates zero or one Phrase.
    - `.flush()` generates zero items when no text-segments have been accumulated
    - `flush()` resets the accumulator to its initial empty state.

    So far, phrases are used only by the Anchor class.
    """

    def __init__(self):
        self._text_segments: list[TextSegment] = []

    def add(self, text_segment: TextSegment) -> None:
        """Add `text_segment` to this collection."""
        self._text_segments.append(text_segment)

    def flush(self) -> Iterator[Phrase]:
        """Generate each of the stored `TextSegment` objects and clears the accumulator."""
        # -- harvest accumulated text-segments and empty the accumulator --
        text_segments = self._text_segments[:]
        self._text_segments.clear()

        if not text_segments:
            return

        yield tuple(text_segments)


class _ElementAccumulator:
    """Accumulates sequential `TextSegment`s and forms them into an element on flush().

    The text segments come from element text or tails and any contiguous phrasing elements that
    follow that text or tail.

    - The accumulator starts empty.
    - `.flush()` is an element iterator and generates zero or one Element.
    - `.flush()` generates zero elements when no text-segments have been accumulated or the ones
      that have been accumulated contain only whitespace.
    - `flush()` resets the accumulator to its initial empty state.
    """

    def __init__(self, element: Flow):
        self._element = element
        self._text_segments: list[TextSegment] = []

    def add(self, text_segment: TextSegment) -> None:
        """Add `text_segment` to this Element-under-construction."""
        self._text_segments.append(text_segment)

    def flush(self, ElementCls: type[Element] | None) -> Iterator[Element]:
        """Generate zero-or-one document-`Element` object and clear the accumulator."""
        # -- normalized-text must be computed before resetting the accumulator --
        normalized_text = self._normalized_text

        # -- harvest accumulated text-segments and empty the accumulator --
        text_segments = self._text_segments[:]
        self._text_segments.clear()

        if not text_segments or not normalized_text:
            return

        # -- if we don't have a more specific element-class, choose one based on the text --
        if ElementCls is None and self._element._is_in_figcaption:
            ElementCls = FigureCaption
        # -- a heading in a figure labels the figure rather than starting a section --
        if ElementCls is Title and self._element._is_in_figure:
            ElementCls = FigureCaption
        if ElementCls is None:
            ElementCls = derive_element_type_from_text(normalized_text)
            # -- normalized text that contains only a single character is skipped unless it
            # -- identifies as a list-item or is ruby base text, which had a reading next to it --
            if ElementCls is None:
                if not _has_ruby_base_text(text_segments):
                    return
                ElementCls = Text
            # -- derived ListItem means text starts with a bullet character that needs removing --
            if ElementCls is ListItem:
                normalized_text = clean_bullets(normalized_text)
                if not normalized_text:
                    return

        category_depth = self._category_depth(ElementCls)

        yield ElementCls(
            normalized_text,
            metadata=ElementMetadata(
                **_consolidate_annotations(ts.annotation for ts in text_segments),
                category_depth=category_depth,
                page_number=self._element._page_number,
            ),
        )

    def _category_depth(self, ElementCls: type[Element]) -> int | None:
        """`category_depth` from heading level (Title) or list-nesting (ListItem).

        Delegates to the shared `category_depth_from_html_tag` helper so the v1 and v2 (ontology)
        HTML parsers compute `category_depth` identically.
        """
        tag = self._element.tag
        details_ancestor_count = 0
        if ElementCls is Title:
            # -- text anywhere in a `<summary>` label, such as inside a wrapping `<p>`, is placed by
            # -- the `<details>` nesting of that label rather than by its own tag --
            summary = (
                self._element
                if tag == "summary"
                else next(self._element.iterancestors("summary"), None)
            )
            if summary is not None:
                tag = "summary"
                details_ancestor_count = sum(1 for _ in summary.iterancestors("details"))
        return category_depth_from_html_tag(
            ElementCls,
            tag,
            list_ancestor_count=_list_item_depth(self._element),
            details_ancestor_count=details_ancestor_count,
        )

    @property
    def _normalized_text(self) -> str:
        """Consolidate text-segment text values into a single whitespace-normalized string.

        This normalization is suitable for text inside a block element including any segments from
        phrasing elements immediately following that text. The spec is:

        - All text segments are concatenated (without adding or removing whitespace)
        - Leading and trailing whitespace are removed.
        - Each run of whitespace in the string is reduced to a single space.

        For example:
          "  \n   foo  bar\nbaz bada \t bing\n  "
        becomes:
          "foo bar baz bada bing"
        """
        return " ".join("".join(ts.text for ts in self._text_segments).split())


class _PreElementAccumulator(_ElementAccumulator):
    """Accumulator specific to `<pre>` element, preserves (most) whitespace in normalized text."""

    @property
    def _normalized_text(self) -> str:
        """Consolidate `texts` into a single whitespace-normalized string.

        This normalization is specific to the `<pre>` element. Only a leading and or trailing
        newline is removed. All other whitespace is preserved.
        """
        text = "".join(ts.text for ts in self._text_segments)

        start = 1 if text.startswith("\n") else 0
        end = -1 if text.endswith("\n") else len(text)

        return text[start:end]


# ------------------------------------------------------------------------------------------------
# CUSTOM ELEMENT-CLASSES
# ------------------------------------------------------------------------------------------------


# -- FLOW (BLOCK-ITEM) ELEMENTS ------------------------------------------------------------------


class Flow(etree.ElementBase):
    """Base and default class for elements that act like a div.

    These can contain other flow elements or phrasing elements.
    """

    # -- by default, choose the element class based on the form of the text --
    _ElementCls = None

    @property
    def is_phrasing(self) -> bool:
        return False

    @cached_property
    def _page_number(self) -> int | None:
        """Read the nearest page number, including `data-page_number` from `elements_to_html`.

        Phrasing ancestors are included, so an image inside an `<a>` gets its container's page.
        """
        for element in itertools.chain((self,), self.iterancestors()):
            page_attr = element.get("data-page-number", element.get("data-page_number"))
            if page_attr is None:
                continue
            try:
                return int(page_attr)
            except (ValueError, TypeError):
                continue
        return None

    @property
    def _is_in_figure(self) -> bool:
        """True when this element is inside a `<figure>` that is traversed.

        The partitioner starts at the first `<main>`, which is the outermost one around this
        element, so a figure around that one isn't traversed. One around a nested `<main>` is.
        """
        # -- outermost first --
        tags = [e.tag for e in self.iterancestors("figure", "main")][::-1]
        return "figure" in (tags[tags.index("main") :] if "main" in tags else tags)

    @cached_property
    def _is_in_figcaption(self) -> bool:
        """True when this is a figure's `<figcaption>` or inside one, but not in a nested figure."""
        for element in itertools.chain((self,), self.iterancestors()):
            if isinstance(element, FigureCaptionBlock):
                return not element.is_phrasing
            if isinstance(element, Figure):
                return False
        return False

    def iter_elements(self) -> Iterator[Element]:
        """Generate paragraph string for each block item within."""
        # -- place child elements in a queue --
        q: deque[Flow | Phrasing] = deque(self)

        yield from self._element_from_text_or_tail(self.text or "", q, self._ElementCls)

        # -- the same loop as `._iter_block_items()`, repeated so each level of nesting adds one
        # -- generator to the stack rather than two, which would halve the nesting depth that
        # -- can be traversed before reaching Python's recursion limit --
        while q:
            assert not q[0].is_phrasing
            block_item = cast(Flow, q.popleft())
            yield from block_item.iter_elements()
            yield from self._element_from_text_or_tail(block_item.tail or "", q)

    def _iter_block_items(self, q: deque[Flow | Phrasing]) -> Iterator[Element]:
        """Generate elements for each block in `q`, along with its tail and contiguous phrasing."""
        while q:
            assert not q[0].is_phrasing
            block_item = cast(Flow, q.popleft())
            yield from block_item.iter_elements()
            yield from self._element_from_text_or_tail(block_item.tail or "", q)

    @cached_property
    def _element_accum(self) -> _ElementAccumulator:
        """Text-segment accumulator suitable for this block-element."""
        return _ElementAccumulator(self)

    def _element_from_text_or_tail(
        self, text: str, q: deque[Flow | Phrasing], ElementCls: type[Element] | None = None
    ) -> Iterator[Element]:
        """Generate zero-or-one paragraph formed from text and leading phrasing elements.

        Note this mutates `q` by popping phrasing elements off as they are processed.
        """
        element_accum = self._element_accum

        for node in self._iter_text_segments(text, q):
            if isinstance(node, TextSegment):
                element_accum.add(node)
            else:
                # -- otherwise x is an Element, which terminates any accumulating Element --
                yield from element_accum.flush(ElementCls)
                yield node

        yield from element_accum.flush(ElementCls)

    def _iter_text_segments(
        self, text: str, q: deque[Flow | Phrasing]
    ) -> Iterator[TextSegment | Element]:
        """Generate zero-or-more `TextSegment`s or `Element`s from text and leading phrasing.

        Note that while this method is named "._iter_text_segments()", it can also generate
        `Element` objects when a block item is nested within a phrasing element. This is not
        technically valid HTML, but folks write some wacky HTML and the browser is pretty forgiving
        so we try to do the right thing (what the browser does) when that happens, generally
        interpret each nested block as its own paragraph and generate a separate `Element` object
        for each.

        This method is used to process the text or tail of a block element, including any phrasing
        elements immediately following the text or tail.

        For example, this <div>:

            <div>
               For a <b>moment, <i>nothing</i> happened.</b>
               <p>Then, after a second or so, nothing continued to happen.</p>
               The dolphins had always believed that <em>they</em> were far more intelligent.
            </div>

        Should generate three distinct elements:
        - One for the div's text "For a " and the <b> phrasing element after it,
        - one for the <p> element, and
        - one for the tail of the <p> and the phrasing <em> element that follows it.

        This method is invoked to process the first line beginning "For a" and the third line
        beginning "The dolphins", in two separate calls.

        Note this method mutates `q` by popping phrasing elements off as they are processed.
        """
        yield TextSegment(text, {})
        while q and q[0].is_phrasing:
            e = cast(Phrasing, q.popleft())
            yield from e.iter_text_segments()


class BlockItem(Flow):
    """Custom element-class for `<p>` element, `<h1>`, and others like it.

    These can appear in a flow container like a div but can only contain phrasing content.
    """

    # -- Turns out there are no implementation differences so far between Flow and BlockItem, but
    # -- maintaining the distinction for now. We may use it to add hierarchy information or
    # -- customize how we deal with invalid HTML that places flow items inside one of these.


class Heading(Flow):
    """An `<h1>..<h6>` element.

    These are distinguished because they generate a `Title` element.
    """

    _ElementCls = Title


class Figure(Flow):
    """A `<figure>` element, such as an image, code listing or table with its `<figcaption>`.

    It is traversed like a `<div>`. The distinct class keeps a list item from adopting a figure as
    though it were a plain paragraph.
    """

    def iter_elements(self) -> Iterator[Element]:
        """Tell the list items and links being traversed which elements are this figure's.

        A list item links the blocks after its `ListItem` to it, but a figure inside phrasing, like
        `<li><a><figure>`, is generated before the item's text. The item needs to know which of the
        elements before its `ListItem` came from a figure to link those too. A link needs to know
        so it can annotate its text rather than the figure.
        """
        list_items: list[ListItemBlock] = []
        anchors: list[Anchor] = []
        for ancestor in self.iterancestors():
            if isinstance(ancestor, Figure):
                break
            if isinstance(ancestor, ListItemBlock) and ancestor._figure_root_ids is not None:
                list_items.append(ancestor)
            elif isinstance(ancestor, Anchor) and ancestor._figure_element_ids is not None:
                anchors.append(ancestor)

        elements = super().iter_elements()
        if list_items:
            elements = iter(set_element_hierarchy(list(elements)))

        for element in elements:
            for anchor in anchors:
                anchor._figure_element_ids.add(id(element))
            if element.metadata.parent_id is None:
                for list_item in list_items:
                    list_item._figure_root_ids.add(id(element))
            yield element


class Summary(Heading):
    """A `<summary>` element, the visible label of a `<details>` disclosure widget.

    The label is a `Title` even when it follows an image (such as an expand/collapse icon) or is
    wrapped in an ordinary block like `<p>`, `<div>` or `<h3>`, so each widget still starts a new
    section when chunking by title.
    """

    def iter_elements(self) -> Iterator[Element]:
        yield from self._iter_label_elements(self)

    def _iter_label_elements(self, block: Flow) -> Iterator[Element]:
        """Generate the elements in `block`, making its text a `Title`.

        An image inside the text doesn't split the label. It is generated after the `Title`.
        """
        accum = block._element_accum
        images: list[Element] = []  # -- images since the current run of text began --

        def flush() -> Iterator[Element]:
            yield from accum.flush(Title)
            yield from images
            images.clear()

        q: deque[Flow | Phrasing] = deque(block)
        text = block.text or ""
        while True:
            for node in block._iter_text_segments(text, q):
                if isinstance(node, TextSegment):
                    accum.add(node)
                elif isinstance(node, Image) and accum._normalized_text:
                    images.append(node)
                else:
                    yield from flush()
                    yield node

            if not q:
                break

            child = cast(Flow, q.popleft())
            if isinstance(child, ImageBlock) and accum._normalized_text:
                images.extend(child.iter_elements())
            else:
                yield from flush()
                # -- descend into a plain or heading wrapper, so label text after an icon inside it
                # -- is still a `Title`; a table, list, etc. keeps its own type --
                if type(child) in (Flow, BlockItem, Heading):
                    yield from self._iter_label_elements(child)
                else:
                    yield from child.iter_elements()
            text = child.tail or ""

        yield from flush()


class ListBlock(Flow):
    """Either a `<ul>` or `<ol>` element, maybe a `<dl>` element at some point.

    The primary reason for distinguishing these is because they increment the hierarchy depth for
    lists that are nested inside them.

    Can only contain `<li>` elements (ignoring `<script>` and `<template>`). A list nested inside
    must actually be a child of one of these `<li>` elements.
    """

    # TODO: might want alternate `.iter_elements()` since these can only contain `<li>` elements and
    # not text nodes (I believe).


class ListItemBlock(Flow):
    """A `<li>` element.

    These are distinguished because they generate a `ListItem` element.
    """

    _ElementCls = ListItem

    # -- `id()` of each unparented element generated by a figure in this item. None unless this item
    # -- is being traversed, so a figure doesn't register with an item outside the traversal, like
    # -- one around the `<main>` the partitioner starts at. --
    _figure_root_ids: set[int] | None = None

    def iter_elements(self) -> Iterator[Element]:
        """Generate a `ListItem` for leading text, then the item's other blocks as its children.

        Blocks other than the leading text, like a continuation paragraph or an image, keep their
        own type and are linked to the `ListItem` using `parent_id`. The hierarchy rules can't form
        this link because they have no way to distinguish a block inside this list item from one
        that follows the list.

        A figure before the leading text is generated first, linked to the `ListItem` as well.

        An item led by anything other than text, like a heading or an image, gets the normal
        traversal. It can still form a `ListItem` of its own later, like one from bulleted text
        after an image, directly or in a block like `<p>`. The first one is linked to like a leading
        `ListItem`: the blocks after it, including a nested list and any later `ListItem` of this
        item, are linked to it before an enclosing list item can claim them. A `ListItem` of a list
        nested in this item is deeper than this item, so it's never taken to be one of its own.

        Both cases are traversed in this one generator, so each level of list nesting adds no more
        generators to the stack than the normal traversal does.
        """
        leading_figures: list[Figure] = []
        found = self._find_leading_text(self, leading_figures)
        own_item_depth: int | None = None
        if isinstance(found, tuple):
            list_item, continuations = found
            for figure in leading_figures:
                for element in set_element_hierarchy(list(figure.iter_elements())):
                    if element.metadata.parent_id is None:
                        element.metadata.parent_id = list_item.id
                    yield element
            yield list_item
            elements: Iterator[Element] = itertools.chain.from_iterable(continuations)
        else:
            list_item = None
            elements = super().iter_elements()
            own_item_depth = _list_item_depth(self)

        # -- a figure's elements before the first `ListItem`, and the elements after them. They are
        # -- held until it's known whether this item has a `ListItem` to link the figure to. --
        self._figure_root_ids = set()
        held: list[Element] = []

        for element in elements:
            if (
                own_item_depth is not None
                and list_item is None
                and isinstance(element, ListItem)
                and (element.metadata.category_depth or 0) <= own_item_depth
                and element.metadata.parent_id is None
                and id(element) not in self._figure_root_ids
            ):
                list_item = element
                for held_element in held:
                    if (
                        id(held_element) in self._figure_root_ids
                        and held_element.metadata.parent_id is None
                    ):
                        held_element.metadata.parent_id = list_item.id
                yield from held
                held.clear()
            elif list_item is None:
                if held or id(element) in self._figure_root_ids:
                    held.append(element)
                    continue
            # -- a heading starts a section, the hierarchy rules link it and what follows it --
            elif isinstance(element, Title):
                yield element
                yield from elements
                return
            # -- a block inside a nested list item is already linked to that item --
            elif element.metadata.parent_id is None:
                element.metadata.parent_id = list_item.id
            yield element

        self._figure_root_ids = None
        yield from held

    def _find_leading_text(
        self, block: Flow, figures: list[Figure]
    ) -> tuple[Element, list[Iterator[Element]]] | bool:
        """The `ListItem` for the text `block` starts with, and generators of the elements after it.

        The generators, in order, generate the rest of `block`, including the rest of each wrapper
        the text was found in. They are returned rather than run here so the caller runs them at
        its own level of the stack.

        Returns True instead when `block` is blank, and False when something other than text comes
        first. Only figures, removed blocks and blank blocks like an empty paragraph can be skipped
        to reach the leading text, and wrappers like `<div>` are searched recursively. Each figure
        skipped is added to `figures` for the caller to generate. Blankness is decided
        by this same search, so each block is examined once however deeply blank blocks are
        nested. Any text, including text after an empty block, is not blank.

        What leads is decided from the HTML tree, without generating the elements of a child that
        doesn't lead. The caller falls back to the normal traversal when there's no leading text, so
        generating them here would double the work at each level of list nesting.
        """
        q: deque[Flow | Phrasing] = deque(block)
        text = block.text or ""
        is_own_text = block is self

        while True:
            # -- a block nested in phrasing is not valid HTML; it can't be told apart from the text
            # -- around it here, so such an item gets the normal traversal.
            if self._starts_with_block_in_phrasing(q):
                return False

            # -- use the accumulator of this list item to retain its list-nesting depth --
            list_item = next(self._element_from_text_or_tail(text, q, ListItem), None)

            # -- the normal traversal removes a leading bullet, like "•", from text other than this
            # -- item's own first text or the text of a sole block, so the text is the same here.
            # -- A bullet alone is dropped, as there. --
            if list_item is not None and not is_own_text and not self._is_sole_text_block:
                list_item.text = clean_bullets(list_item.text)
                if not list_item.text:
                    list_item = None

            if list_item is not None:
                list_item.metadata.page_number = block._page_number
                return list_item, [block._iter_block_items(q)]

            # -- every text, phrasing and child so far was blank or removed --
            if not q:
                return True

            child = cast(Flow, q.popleft())

            # -- only an ordinary text block can provide the leading text, not a table, image,
            # -- heading, code block, or nested list --
            if type(child) in (Flow, BlockItem):
                found = self._find_leading_text(child, figures)
                if isinstance(found, tuple):
                    list_item, continuations = found
                    continuations.append(block._element_from_text_or_tail(child.tail or "", q))
                    continuations.append(block._iter_block_items(q))
                    return list_item, continuations
                if not found:
                    return False
            elif isinstance(child, Figure):
                figures.append(child)
            elif not isinstance(child, RemovedBlock):
                return False

            text = child.tail or ""
            is_own_text = False

    @cached_property
    def _is_sole_text_block(self) -> bool:
        """True when this item holds only one ordinary block of text, like `<li><p>text</p></li>`.

        The normal traversal uses the text of such a block as this item's own text.
        """
        if len(self) != 1 or (self.text or "").strip():
            return False
        child = self[0]
        return (
            type(child) in (Flow, BlockItem)
            and not (child.tail or "").strip()
            and all(node.is_phrasing for node in child.iterdescendants())
        )

    @staticmethod
    def _starts_with_block_in_phrasing(q: deque[Flow | Phrasing]) -> bool:
        """True when a phrasing element at the start of `q` contains a block element."""
        for node in q:
            if not node.is_phrasing:
                return False
            if not all(descendant.is_phrasing for descendant in node.iterdescendants()):
                return True
        return False


class Pre(BlockItem):
    """Custom element-class for `<pre>` element.

    Can only contain phrasing content. Generates CodeSnippet elements to preserve
    code formatting including whitespace and line breaks.
    """

    _ElementCls = CodeSnippet

    @cached_property
    def _element_accum(self) -> _ElementAccumulator:
        """Text-segment accumulator suitable for this block-element."""
        return _PreElementAccumulator(self)


class ImageBlock(Flow):
    """Custom element-class for `<img>` elements."""

    BASE64_IMAGE_REGEX = re.compile(
        r"^data:\s*(image/[^;,]+)(?:;[^,]*)?;\s*base64\s*,(.*)",
        re.IGNORECASE | re.DOTALL | re.ASCII,
    )

    def iter_elements(self) -> Iterator[Element]:
        """Generate an Image element based on `src`, `data-src`, and `alt`."""
        img_src = self.get("data-src", "").strip() or self.get("src", "").strip()
        img_alt = self.get("alt", "").strip()

        if not img_src:  # Early exit if no image source
            return

        mime_match = self.BASE64_IMAGE_REGEX.match(img_src)
        img_mime_type = (
            re.sub(r"[\t\n\f\r ]+", "", mime_match.group(1)).lower() if mime_match else None
        )
        img_base64 = None
        if mime_match:
            payload = unquote(mime_match.group(2).split("#", 1)[0])
            img_base64 = re.sub(r"[\t\n\f\r ]+", "", payload)

        yield Image(
            text=img_alt,
            metadata=ElementMetadata(
                image_mime_type=img_mime_type,
                image_base64=img_base64,
                image_url=None if mime_match else img_src,
                page_number=self._page_number,
            ),
        )


class TableBlock(Flow):
    """Custom element-class for `<table>` element."""

    # -- an inline style that raises an element, like `<sup>`, or takes it out of the line, like a
    # -- block. An element is raised by a keyword, a length above zero, or an offset like
    # -- `position: relative; top: -3pt`. --
    STANDS_APART_STYLE_REGEX = re.compile(
        r"(?:^|;)\s*(?:"
        r"vertical-align\s*:\s*(?:(?:super|top|text-top)\b|\+?[\d.]*[1-9])"
        r"|top\s*:\s*-[\d.]*[1-9]"
        r"|bottom\s*:\s*\+?[\d.]*[1-9]"
        r"|display\s*:\s*(?:none|block|flow-root|flex|grid|list-item|table)\b"
        r"|visibility\s*:\s*hidden\b"
        r"|(?:margin|padding)-(?:left|right)\s*:\s*[+-]?[\d.]*[1-9]"
        # -- the shorthand: one value for all sides, or the second or fourth value --
        r"|(?:margin|padding)\s*:\s*(?:[+-]?[0.]*[1-9][\d.]*[a-z%]*\s*(?:[;!]|$)"
        r"|(?:[^\s;]+\s+|(?:[^\s;]+\s+){3})[+-]?[\d.]*[1-9])"
        r"|float\s*:\s*(?:left|right)\b"
        r"|position\s*:\s*(?:absolute|fixed)\b"
        r")",
        re.IGNORECASE,
    )

    def iter_elements(self) -> Iterator[Table]:
        """Generate paragraph string for each block item within."""

        # -- NOTE this algorithm handles a nested-table by parsing all of its text into the text
        # -- for the _cell_ containing the table (and this is recursive, so a table nested within
        # -- a cell within a table within a cell too.)

        html_parts = ["<table>"]
        caption_texts: list[str] = []
        row_texts: list[str] = []

        def stands_apart(child: etree._Element) -> bool:
            """True when the text of `child` is never part of a word of the text beside it.

            Inline markup like `<b>` or `<sub>` can split a word or number, so it does not stand
            apart. A block item does, as do a line break and an element whose content is removed
            from paragraphs, like a button. Cells of a nested table, options, and the parts of a
            fieldset or figure have no element-class of their own, and `<sup>` stands apart so
            10<sup>6</sup> isn't "106". An inline style can do the same as those tags. Hidden text,
            such as a sort key, is not part of a word beside it either.
            """
            return (
                not cast("Flow | Phrasing", child).is_phrasing
                or isinstance(child, (LineBreak, RemovedPhrasing))
                or child.tag in ("fieldset", "figcaption", "legend", "option", "sup", "td", "th")
                or child.get("hidden") is not None
                or self.STANDS_APART_STYLE_REGEX.search(child.get("style", "")) is not None
            )

        def are_separate_numbers(before: str, after: str) -> bool:
            """True when joining these texts would run two numbers together.

            Like "1,234" and a footnote "1" becoming "1,2341", "26.1%" and "1" becoming "26.1%1",
            or "$100" and "$200" becoming "$100$200".
            """
            return (after[0].isdigit() or after[0] in "$\u20ac\u00a3\u00a5") and (
                before[-1].isdigit() or before[-1] in "%)"
            )

        def text_nodes(node: etree._Element, in_math: bool = False) -> Iterator[str]:
            """Text of `node` in document order, like `.itertext()`, plus each image's `alt`.

            An image in a cell, such as a check mark with `alt="Yes"`, is often all the cell
            holds, so its alt text is the cell's text. A `<select>` with options marked `selected`
            contributes only those options, each by its `label` when set, as a browser shows it, so
            a seat picker set to 10 reads "10 seats".

            A " " is also generated on each side of an element that stands apart, and of every
            element of MathML or KaTeX, where position rather than whitespace separates symbols.
            """
            if node.text:
                yield node.text
            for child in node:
                # -- a comment or processing instruction has no `str` tag --
                is_element = isinstance(child.tag, str)
                is_math = in_math or (
                    is_element
                    and (child.tag == "math" or "katex" in child.get("class", "").split())
                )
                is_apart = is_math or (is_element and stands_apart(child))
                if is_apart:
                    yield " "
                if child.tag == "img":
                    if alt := child.get("alt"):
                        yield alt
                elif child.tag == "select" and (
                    selected := [o for o in child.iter("option") if o.get("selected") is not None]
                ):
                    for option in selected:
                        yield " "
                        if label := option.get("label"):
                            yield label
                        else:
                            yield from text_nodes(option, is_math)
                elif is_element:
                    # -- comments and processing instructions contribute no text, as with
                    # -- `.itertext()`, but their tail still does
                    yield from text_nodes(child, is_math)
                if is_apart:
                    yield " "
                if child.tail:
                    yield child.tail

        def sanitized_text_and_html(node: etree._Element, attrs: str = "") -> tuple[str, str]:
            """Text of a cell or caption, and the tag wrapping that escaped text.

            `attrs` contains the validated span attributes for a cell.
            """
            # -- a cell can contain other elements like spans etc. so we can't count on the
            # -- text being directly below the cell. `text_nodes()` gets all of it recursively.
            # -- Whitespace at the edge of a text node, often HTML formatting, becomes one space
            # -- and none is added between nodes that have none, like a browser. Whitespace inside
            # -- a node, such as a line break, is kept.
            parts: list[str] = []
            space_pending = False
            for node_text in text_nodes(node):
                if stripped := node_text.strip():
                    if parts and (
                        space_pending
                        or node_text[0].isspace()
                        or are_separate_numbers(parts[-1], stripped)
                    ):
                        parts.append(" ")
                    parts.append(stripped)
                    space_pending = node_text[-1].isspace()
                else:
                    space_pending = True
            text = "".join(parts)

            # -- Reconstruct the recognized tag, validated attributes, and escaped text.
            escaped_text = html.escape(text)
            body = " ".join("<br/>".join(escaped_text.split("\n")).split())
            tag = f"{node.tag}{attrs}"
            return text, f"<{tag}>{body}</{node.tag}>" if body else f"<{tag}/>"

        span_pattern = re.compile(r"^[ \t\n\f\r]*\+?([0-9]+)")

        def span_attrs(cell: etree._Element) -> str:
            """`colspan`/`rowspan` attributes of `cell`, keeping only valid non-default values.

            Follows HTML's non-negative integer parsing rules (leading ASCII whitespace, optional
            `+`, and an ASCII digit prefix) and caps spans at the HTML limits.
            """
            attrs = ""
            for name, minimum, maximum in (("colspan", 2, 1000), ("rowspan", 0, 65534)):
                raw = cell.get(name)
                if not raw:
                    continue
                match = span_pattern.match(raw)
                if match is None:
                    continue
                digits = match.group(1).lstrip("0") or "0"
                span = maximum if len(digits) > 5 else min(int(digits), maximum)
                if span >= minimum and span != 1:
                    attrs += f' {name}="{span}"'
            return attrs

        def append_row(tr: etree._Element) -> None:
            """Append the text and sanitized HTML for one recognized table row."""
            cell_htmls: list[str] = []
            cell_texts: list[str] = []

            for cell in tr:
                if cell.tag not in ("th", "td"):
                    continue

                cell_text, cell_html = sanitized_text_and_html(cell, span_attrs(cell))
                cell_texts.append(cell_text)
                cell_htmls.append(cell_html)

            # -- Retain empty rows in both plain text and HTML so rowspans spanning across
            # -- an empty `<tr>` keep subsequent rows aligned.
            row_texts.append(" ".join(t for t in cell_texts if t))
            html_parts.extend(("<tr>", "".join(cell_htmls), "</tr>"))

        for child in self:
            if child.tag == "caption":
                caption_text, caption_html = sanitized_text_and_html(child)
                if caption_text:
                    caption_texts.append(caption_text)
                    html_parts.append(caption_html)
            elif child.tag == "tr":
                append_row(child)
            elif child.tag in ("thead", "tbody", "tfoot"):
                html_parts.append(f"<{child.tag}>")
                for tr in child:
                    if tr.tag == "tr":
                        append_row(tr)
                html_parts.append(f"</{child.tag}>")

        # -- a caption alone does not make a table worth emitting --
        if " ".join(row_texts).strip() == "":
            return

        table_text = " ".join(caption_texts + row_texts).strip()

        html_parts.append("</table>")
        yield Table(
            table_text,
            metadata=ElementMetadata(
                text_as_html="".join(html_parts), page_number=self._page_number
            ),
        )


class RemovedBlock(Flow):
    """Elements that are to be ignored.

    An element may be ignored because it commonly contains boilerplate that would dilute the meaning
    extracted rather than contribute to it.

    All contents of a removed block item are ignored but its tail is emitted by its container.
    """

    def iter_elements(self) -> Iterator[Element]:
        """Don't generate any document-elements."""
        return
        yield


# -- PHRASING ELEMENTS ---------------------------------------------------------------------------


class Phrasing(etree.ElementBase):
    """Base-class for phrasing (inline/run) elements like bold and italic."""

    @property
    def is_phrasing(self) -> bool:
        return True

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment | Element]:
        """Generate text segments for text, children, and tail of this element."""
        inside_emphasis = self._inside_emphasis(enclosing_emphasis)

        yield from self._iter_text_segment(inside_emphasis)

        # -- Recurse into any nested tags. All child tags are assumed to also be phrasing tags. --
        yield from self._iter_child_text_segments(inside_emphasis)

        # -- It is the phrasing element's job to emit its tail when it has one (there is no one
        # -- else who can do it). Note that the tail gets the _enclosing-emphasis_, not the
        # -- _inside-emphasis_ since the tail occurs after this phrasing element's closing tag.
        yield from self._iter_tail_segment(enclosing_emphasis)

    def _annotation(self, text: str, emphasis: str) -> Annotation:
        """Emphasis annotations that apply to text inside this element.

        No annotations are added when the text contains only whitespace. Otherwise, emphasis
        annotations are returned for the text contents, normalized as it will appear in the
        document-element.

        Emphasis annotations apply to the contents of all elements enclosed by the emphasis element.
        Sub-classes like the one for anchor elements that add non-emphasis annotations will need to
        override this method.
        """
        # -- emphasis annotation is only added when there is both emphasis and non-whitespace text
        # -- to apply it to
        return MappingProxyType(
            {"emphasized_text_contents": normalized_text, "emphasized_text_tags": emphasis}
            if (normalized_text := _normalize_text(text)) and emphasis
            else {}
        )

    def _inside_emphasis(self, enclosing_emphasis: str) -> str:
        """By default, the inside emphasis is the same as the outside emphasis.

        This method is overridden by sub-classes that annotate particular emphasis types but many
        phrasing elements do not contribute to annotations.
        """
        return enclosing_emphasis

    def _iter_child_text_segments(self, emphasis: str) -> Iterator[TextSegment | Element]:
        """Generate zero-or-more text-segments for phrasing children of this element.

        All generated text segments will be annotated with `emphasis` when it is other than the
        empty string.
        """
        q: deque[Flow | Phrasing] = deque(self)
        # -- Recurse into any nested tags. Phrasing children contribute `TextSegment`s to the
        # -- stream. Block children contribute document `Element`s. Note however that a phrasing
        # -- child can also produce an `Element` from any nested block element.
        while q:
            child = q.popleft()
            if child.is_phrasing:
                yield from cast(Phrasing, child).iter_text_segments(emphasis)
            else:
                yield from cast(Flow, child).iter_elements()
                yield from self._iter_text_segments_from_block_tail_and_phrasing(
                    child.tail or "", q, emphasis
                )

    def _iter_tail_segment(self, emphasis: str) -> Iterator[TextSegment]:
        """Generate zero-or-one text-segment for tail of this element.

        No text-segment is generated when this element has no tail node. However a segment _is_
        generated for a whitespace-only tail node.
        """
        if tail := self.tail:
            yield TextSegment(tail, self._annotation(tail, emphasis))

    def _iter_text_segment(self, emphasis: str) -> Iterator[TextSegment]:
        """Generate zero-or-one text-segment for text of this element.

        No text-segment is generated when this element has no text node. However a segment _is_
        generated for a whitespace-only text node.
        """
        if text := self.text:
            yield TextSegment(text, self._annotation(text, emphasis))

    def _iter_text_segments_from_block_tail_and_phrasing(
        self, tail: str, q: deque[Flow | Phrasing], emphasis: str
    ) -> Iterator[TextSegment | Element]:
        """Generate zero-or-more `TextSegment`s or `Element`s from tail+phrasing of block child.

        When this phrasing element contains a block child (not valid HTML but accepted by
        browsers), the tail of that block child and any phrasing elements contiguous with that tail
        also need to contribute their text. This method takes care of that job.

        Note this mutates `q` by popping phrasing elements off as they are processed.
        """
        if tail:
            yield TextSegment(tail, self._annotation(tail, emphasis))
        while q and q[0].is_phrasing:
            e = cast(Phrasing, q.popleft())
            yield from e.iter_text_segments(emphasis)


class Math(Flow, Phrasing):
    """Custom element-class for `<math>` element.

    Provides basic math annotations.
    """

    @property
    def is_phrasing(self) -> bool:
        return (self.get("display") or "").strip().lower() != "block"

    @property
    def _latex(self) -> str | None:
        """Parse basic MathML/Latex"""
        if len(self) == 1 and not (self.text or "").strip() and not (self[0].tail or "").strip():
            semantics = self.find("./semantics")
            if semantics is not None:
                annotations_by_encoding: dict[str, str] = {}
                for child in semantics:
                    if child.tag != "annotation":
                        continue

                    encoding = child.get("encoding")

                    if encoding is None:
                        continue

                    encoding = encoding.strip().lower()
                    if encoding not in TEX_ENCODINGS or encoding in annotations_by_encoding:
                        continue

                    annotations_latex = child.text

                    if annotations_latex is not None and annotations_latex.strip():
                        annotations_by_encoding[encoding] = annotations_latex.strip()

                for encoding in TEX_ENCODINGS:
                    if encoding in annotations_by_encoding:
                        return annotations_by_encoding[encoding]

        alt_text = self.get("alttext")
        if alt_text is not None and alt_text.strip():
            return alt_text

        return None

    @cached_property
    def _page_number(self) -> int | None:
        """Page number from the nearest valid ancestor, including phrasing wrappers."""
        element: etree._Element | None = self
        while element is not None:
            page_attr = element.get("data-page-number", element.get("data-page_number"))
            if page_attr is not None:
                try:
                    return int(page_attr)
                except (ValueError, TypeError):
                    pass
            element = element.getparent()

        return None

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment | Element]:
        """Emit inline math as phrasing content."""
        if latex := self._latex:
            yield TextSegment(
                latex,
                self._annotation(latex, enclosing_emphasis),
            )

        yield from self._iter_tail_segment(enclosing_emphasis)

    def iter_elements(self) -> Iterator[Element]:
        """Emit display math as its own document element."""
        if latex := self._latex:
            yield Text(
                latex,
                metadata=ElementMetadata(page_number=self._page_number),
            )

    @staticmethod
    def _normalize_katex(root: etree._Element) -> None:
        """Remove redundant KaTeX visual HTML when usable MathML is present."""

        for katex in root.xpath(
            ".//*[contains(concat(' ', normalize-space(@class), ' '), ' katex ')]"
        ):
            mathml = None
            visual = None

            for child in katex:
                classes = child.get("class")
                if classes is None:
                    continue

                classes = classes.split()

                if "katex-mathml" in classes:
                    mathml = child
                elif "katex-html" in classes:
                    visual = child

            if mathml is None or visual is None:
                continue

            if katex.xpath("ancestor::table"):
                continue

            math = mathml.find(".//math")

            if math is None or not math._latex:
                continue

            tail = visual.tail
            previous = visual.getprevious()

            katex.remove(visual)

            if tail:
                if previous is not None:
                    previous.tail = (previous.tail or "") + tail
                else:
                    katex.text = (katex.text or "") + tail


class Anchor(Phrasing):
    """Custom element-class for `<a>` element.

    Provides link annotations.
    """

    # -- `id()` of each element generated by a figure in this link. None unless this link is being
    # -- traversed. --
    _figure_element_ids: set[int] | None = None

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment | Element]:
        """Generate text segments for contents and tail of this element, when they exist.

        Phrasing is emitted as `TextSegment` objects. Any nested block items (not valid HTML but
        are accepted by browser so can occur) are emitted as `Element` objects.

        When an anchor contains a nested block element, there can be multiple phrases and/or
        elements. Link annotation is only added to the first phrase or element. Otherwise the link
        annotation would span multiple document-elements. A figure's elements only get it when no
        other text in the link can, so a card's title isn't left without the link of its thumbnail.
        """
        self._figure_element_ids = set()
        items = list(self._iter_phrases_and_elements(enclosing_emphasis))
        annotated_idx = self._annotated_item_idx(items, self._figure_element_ids)
        self._figure_element_ids = None

        for idx, x in enumerate(items):
            if isinstance(x, Element):
                yield self._link_annotate_element(x) if idx == annotated_idx else x
            elif idx == annotated_idx and (lts := self._link_text_segment(x)):
                yield lts
            else:
                yield from x

        # -- A tail is emitted when present whether anchor itself was emitted or not --
        yield from self._iter_tail_segment(enclosing_emphasis)

    @staticmethod
    def _annotated_item_idx(
        items: list[Phrase | Element], figure_element_ids: set[int]
    ) -> int | None:
        """Index in `items` of the phrase or element that gets the link annotation, if any.

        That's the first element or non-whitespace phrase outside a figure. When there is none, or
        it's an element without text, like an image with no `alt`, it's the first element with text
        in a figure.
        """
        figure_idx: int | None = None
        for idx, x in enumerate(items):
            if not isinstance(x, Element):
                # -- a whitespace-only phrase will not receive the link annotation (no link text) --
                if _normalize_text("".join(text_segment.text for text_segment in x)):
                    return idx
            elif id(x) in figure_element_ids:
                if figure_idx is None and x.text:
                    figure_idx = idx
            else:
                return idx if x.text else figure_idx
        return figure_idx

    def _iter_phrases_and_elements(self, emphasis: str) -> Iterator[Phrase | Element]:
        """Divide contents (text+children, but not tail) into phrases and document-elements."""
        # -- place child elements in a queue, method calls use some and leave the rest --
        q: deque[Flow | Phrasing] = deque(self)

        yield from self._iter_phrasing(self.text or "", q, emphasis)

        while q:
            assert not q[0].is_phrasing
            block_item = cast(Flow, q.popleft())
            yield from block_item.iter_elements()
            yield from self._iter_phrasing(block_item.tail or "", q, emphasis)

    def _iter_phrasing(
        self, text: str, q: deque[Flow | Phrasing], emphasis: str
    ) -> Iterator[Phrase | Element]:
        """Generate zero-or-more `TextSegment`s or `Element`s from text and leading phrasing.

        Note that while this method is named "._iter_phrasing()", it can also generate `Element`
        objects when a block item is nested within a phrasing element. This is not technically
        valid HTML, but folks write some wacky HTML and the browser is pretty forgiving so we try
        to do the right thing (what the browser does) when that happens, generally interpret each
        nested block as its own paragraph and generate a separate `Element` object for each.

        This method is used to process the text or tail of a block element, including any phrasing
        elements immediately following the text or tail.

        Note this method mutates `q` by popping phrasing elements off as they are processed.
        """
        phrase_accum = _PhraseAccumulator()

        if text:
            phrase_accum.add(TextSegment(text, self._annotation(text, emphasis)))

        while q and q[0].is_phrasing:
            e = cast(Phrasing, q.popleft())
            for x in e.iter_text_segments(emphasis):
                if isinstance(x, TextSegment):
                    phrase_accum.add(x)
                # -- otherwise x is an `Element`, which terminates the accumulating phrase --
                else:
                    yield from phrase_accum.flush()
                    yield x

        # -- emit any phrase remaining in accumulator --
        yield from phrase_accum.flush()

    def _link_annotate_element(self, element: Element) -> Element:
        """Apply this link's annotation to `element` and return it."""
        link_text = element.text
        link_url = self.get("href")

        if not link_text or not link_url:
            return element

        element.metadata.link_texts = (element.metadata.link_texts or []) + [link_text]
        element.metadata.link_urls = (element.metadata.link_urls or []) + [link_url]

        return element

    def _link_text_segment(self, phrase: Phrase) -> TextSegment | None:
        """Consolidate `phrase` into a single text-segment with link annotation.

        Returns None if the phrase contains only whitespace.
        """
        consolidated_text = "".join(text_segment.text for text_segment in phrase)
        link_text = _normalize_text(consolidated_text)
        link_url = self.get("href")

        if not link_text or not link_url:
            return None

        # -- the emphasis annotations must come from the individual text segments in the phrase --
        consolidated_annotations = _consolidate_annotations(
            (
                {"link_texts": [link_text], "link_urls": [link_url]},
                *(text_segment.annotation for text_segment in phrase),
            )
        )

        SegmentCls = RubyBaseTextSegment if _has_ruby_base_text(phrase) else TextSegment
        return SegmentCls(consolidated_text, consolidated_annotations)


class Bold(Phrasing):
    """Provides annotations for bold/strong text."""

    def _inside_emphasis(self, enclosing_emphasis: str) -> str:
        """Emphasis tags that apply to text inside this element.

        Formed by adding "b" (for "bold") to the enclosing emphasis, unless it's already there.
        The returned emphasis tuple is sorted to make its form canonical, which eases testing. For
        Example `("b", "i")` and `("i", "b")` are semantically the same but don't directly compare
        equal in a test. Sorting it basically gives it some set-like properties.
        """
        chars = set(enclosing_emphasis + "b")
        return "".join(sorted(chars))


class Italic(Phrasing):
    """Provides annotations for italic/emphasized text."""

    def _inside_emphasis(self, enclosing_emphasis: str) -> str:
        """Emphasis tags that apply to text inside this element.

        Formed by adding "i" (for "italic") to the enclosing emphasis, unless it's already there.
        """
        chars = set(enclosing_emphasis + "i")
        return "".join(sorted(chars))


class LineBreak(Phrasing):
    """A `<br/>` line-break element.

    It's only special behavior is to add whitespace such that phrasing tight on both sides is not
    joined, like `abc<br/>def` should become "abc def", not "abcdef".
    """

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment]:
        """Generate text segments for text, children, and tail of this element."""
        yield TextSegment("\n", {})
        yield from self._iter_tail_segment(enclosing_emphasis)


class RemovedPhrasing(Phrasing):
    """Phrasing where we want to skip the content.

    - `.is_phrasing` is True so it doesn't break the paragraph like a block.
    - `element.text` is discarded
    - `element.tail` is preserved
    """

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment]:
        """Generate text segment for tail only of this element."""
        yield from self._iter_tail_segment(enclosing_emphasis)


# -- DEFAULT ELEMENT -----------------------------------------------------------------------------


class DefaultElement(Flow, Phrasing):
    """Custom element-class used for any element without an assigned custom element class.

    This includes custom elements like `<my-widget>`, obsolete elements like `<font>`, and elements
    from other vocabularies embedded in the HTML, like Inline XBRL `<ix:nonFraction>`.

    An unrecognized element is _transparent_. Its text, children, and tail are processed as though
    its tags were not there. It is given both Flow (block) and Phrasing (inline) behaviors. It
    identifies as phrasing, so its text is part of the paragraph it appears in, while any block
    items it contains, like `<p>` or `<table>`, each still produce their own document-elements,
    just as they would inside a `<span>`. Its Flow `.iter_elements()` is only called when it is the
    root of the parsed document, like an `<html>` element that has no `<body>`.

    An element whose content should not appear in the document, like `<select>` or `<svg>`, must be
    assigned a removed element-class like `RemovedPhrasing`.
    """

    @property
    def is_phrasing(self) -> bool:
        """If asked (by a parent Flow element), identify as a phrasing element.

        It's not possible to determine the display intent (block|inline) of an unknown element
        (like `<foobar>`) and phrasing is less disruptive, adding the text of this element to any
        text or phrasing content before and after it without starting a new paragraph.
        """
        return True


class FigureCaptionBlock(DefaultElement):
    """A `<figcaption>` element.

    In a figure it's a block. Its text, including text in nested blocks without an element class of
    their own, generates `FigureCaption` elements.

    Outside a figure it's not valid HTML and is transparent like any other unrecognized element.
    """

    _ElementCls = FigureCaption

    @property
    def is_phrasing(self) -> bool:
        """False in a figure, so the caption is separate from the figure's other text."""
        return next(self.iterancestors("figure"), None) is None


class Ruby(DefaultElement):
    """A `<ruby>` element, base text annotated with a reading like furigana.

    Transparent like any other unrecognized element, but marks the text it contains as ruby base
    text so a block holding a single annotated character is not skipped. The readings are removed
    before parsing.
    """

    def iter_text_segments(self, enclosing_emphasis: str = "") -> Iterator[TextSegment | Element]:
        """Generate text segments for contents, marked as ruby base text, and then the tail."""
        inside_emphasis = self._inside_emphasis(enclosing_emphasis)

        # -- truncated markup can leave whole blocks inside a `<ruby>`; the base text ends at the
        # -- first. An image doesn't end it, it can stand for a character with no code point. --
        in_base_text = True
        for x in itertools.chain(
            self._iter_text_segment(inside_emphasis),
            self._iter_child_text_segments(inside_emphasis),
        ):
            if isinstance(x, TextSegment):
                yield RubyBaseTextSegment(*x) if in_base_text else x
            else:
                in_base_text = in_base_text and isinstance(x, Image)
                yield x

        yield from self._iter_tail_segment(enclosing_emphasis)


# ------------------------------------------------------------------------------------------------
# RUBY NORMALIZER
# ------------------------------------------------------------------------------------------------


# -- the open table parts that the start tag of another table part ends --
_ENDED_BY_TABLE_PART = {
    "td": ("td", "th"),
    "th": ("td", "th"),
    "tr": ("tr", "caption"),
    **dict.fromkeys(("thead", "tbody", "tfoot"), ("thead", "tbody", "tfoot", "tr", "caption")),
}


def close_implied_ruby_ends(root: etree._Element) -> None:
    """Close each `<rb>`, `<rp>` and `<rt>` where its omitted end tag belongs.

    HTML allows those end tags to be left out when another ruby part follows, but `lxml` nests the
    following part, and the base text after it, inside the open element. When the ruby markup is
    truncated it nests the rest of the document there too, so a block element also ends the ruby
    part, and the next cell or row of a table ends the cell or row the ruby is in. Move what follows
    back out so removing an `<rt>` or `<rp>` removes only its own content.
    """
    ruby_parts = list(root.iter("rb", "rp", "rt"))

    for part in _table_parts_in_ruby(root) if ruby_parts else ():
        ancestors = itertools.takewhile(lambda a: a.tag != "table", part.iterancestors())
        ended = [a for a in ancestors if a.tag in _ENDED_BY_TABLE_PART[part.tag]]
        if ended:
            _move_out(part, ended[-1])

    for e in ruby_parts:
        first = next(
            (
                d
                for d in e.iterdescendants(etree.Element)
                if (d.tag in ("rb", "rp", "rt", "rtc") and d.getparent() is e)
                or (isinstance(d, Flow) and not isinstance(d, Phrasing))
                or (isinstance(d, FigureCaptionBlock) and not d.is_phrasing)
            ),
            None,
        )
        if first is not None:
            _move_out(first, e)


def _table_parts_in_ruby(root: etree._Element) -> list[etree._Element]:
    """Each table part inside an `<rb>`, `<rp>` or `<rt>`, in document order.

    Collected in one pass so a table part is listed once, however many ruby parts it is nested in.
    """
    ruby_tags = ("rb", "rp", "rt")
    table_parts: list[etree._Element] = []
    depth = 0
    for event, e in etree.iterwalk(
        root, events=("start", "end"), tag=(*ruby_tags, *_ENDED_BY_TABLE_PART)
    ):
        if e.tag in ruby_tags:
            depth += 1 if event == "start" else -1
        elif event == "start" and depth:
            table_parts.append(e)
    return table_parts


def _move_out(first: etree._Element, e: etree._Element) -> None:
    """Move `first`, a descendant of `e`, and everything after it in `e` to directly after `e`."""
    # -- `first` can be inside phrasing like `<b>`; what follows that phrasing moves out too --
    moved = [first, *first.itersiblings()]
    parent = first.getparent()
    while parent is not e:
        moved[-1].tail = ((moved[-1].tail or "") + (parent.tail or "")) or None
        parent.tail = None
        moved.extend(parent.itersiblings())
        parent = parent.getparent()
    tail, e.tail = e.tail, None
    anchor = e
    for m in moved:
        anchor.addnext(m)
        anchor = m
    if tail:
        anchor.tail = (anchor.tail or "") + tail


# ------------------------------------------------------------------------------------------------
# TEXT-ELEMENT CLASSIFIER
# ------------------------------------------------------------------------------------------------


def derive_element_type_from_text(text: str) -> type[Text] | None:
    """Produce a document-element of the appropriate sub-type for `text`."""
    if is_bulleted_text(text):
        return ListItem

    if is_us_city_state_zip(text):
        return Address

    if is_email_address(text):
        return EmailAddress

    if len(text) < 2:
        return None

    if is_possible_narrative_text(text):
        return NarrativeText

    return Text


# ------------------------------------------------------------------------------------------------
# HTML PARSER
# ------------------------------------------------------------------------------------------------


# -- elements that don't have a registered class get DefaultElement --
fallback = etree.ElementDefaultClassLookup(element=DefaultElement)
# -- elements that do have a registered class are assigned that class via lookup --
element_class_lookup = etree.ElementNamespaceClassLookup(fallback)


def create_html_parser(*, huge_tree: bool = False) -> etree.HTMLParser:
    """Create a parser with a document-local error log and the partitioner's tag classes."""
    # Bare comments and processing instructions have no is_phrasing attribute (#4358).
    parser = etree.HTMLParser(remove_comments=True, remove_pis=True, huge_tree=huge_tree)
    parser.set_element_class_lookup(element_class_lookup)
    return parser


html_parser = create_html_parser()

# -- register classes --
element_class_lookup.get_namespace(None).update(
    {
        # -- flow/containers --
        "address": Flow,
        "article": Flow,
        "aside": Flow,
        "blockquote": Flow,
        "body": Flow,
        "center": Flow,
        "div": Flow,
        "footer": Flow,
        "header": Flow,
        "hgroup": Flow,
        "main": Flow,
        "section": Flow,
        # -- block items --
        "h1": Heading,
        "h2": Heading,
        "h3": Heading,
        "h4": Heading,
        "h5": Heading,
        "h6": Heading,
        "p": BlockItem,
        "pre": Pre,
        # -- list blocks --
        "dl": ListBlock,
        "ol": ListBlock,
        "ul": ListBlock,
        "dd": ListItemBlock,
        "dt": BlockItem,
        "li": ListItemBlock,
        # -- image --
        "figure": Figure,
        "figcaption": FigureCaptionBlock,
        "img": ImageBlock,
        # -- table --
        "table": TableBlock,
        # -- math --
        "math": Math,
        # -- annotated phrasing --
        "a": Anchor,
        "b": Bold,
        "em": Italic,
        "i": Italic,
        "strong": Bold,
        # -- ruby annotation --
        "ruby": Ruby,
        # -- transparent phrasing --
        "abbr": Phrasing,  # -- abbreviation, like "LLM (Large Language Model)"
        "bdi": Phrasing,  # -- Bidirectional Isolate - important for RTL languages
        "bdo": Phrasing,  # -- Bidirectional Override - maybe reverse
        "big": Phrasing,  # -- deprecated --
        "br": LineBreak,  # -- line break --
        "cite": Phrasing,  # -- title of book or article etc. --
        "code": Phrasing,  # -- monospaced terminal font --
        "data": Phrasing,  # -- similar to `time`, provides machine readable value as attribute --
        "dfn": Phrasing,  # -- definition, like new term in italic when first introduced --
        "kbd": Phrasing,  # -- font that looks like keyboard keys --
        "mark": Phrasing,  # -- like yellow highlighter --
        "meter": Phrasing,  # -- bar thermometer progress-meter thing --
        "q": Phrasing,  # -- inline quotation, usually quoted and maybe italic --
        "s": Phrasing,  # -- strikethrough --
        "samp": Phrasing,  # -- sample terminal output; like markdown back-ticks for inline code --
        "small": Phrasing,  # -- fine-print; maybe likely boilerplate --
        "span": Phrasing,
        "strike": Phrasing,  # -- deprecated - obsolete version of `del` or `s` --
        "sub": Phrasing,  # -- subscript --
        "sup": Phrasing,  # -- superscript --
        "time": Phrasing,  # -- wrap human-readable time to provide machine-readable time as attr --
        "tt": Phrasing,  # -- deprecated - "teletype", obsolete version of `code` or `samp` --
        "u": Phrasing,  # -- red squiggly underline for e.g. spelling mistake; was underscore --
        "var": Phrasing,  # -- variable like "x" in a mathematical expression --
        "wbr": Phrasing,  # -- word-break opportunity; empty --
        # -- removed phrasing --
        "button": RemovedPhrasing,
        "label": RemovedPhrasing,
        # -- removed phrasing, content is not rendered as text --
        "audio": RemovedPhrasing,  # -- content is fallback for browsers without audio support --
        "canvas": RemovedPhrasing,  # -- content is fallback for browsers without canvas support --
        "datalist": RemovedPhrasing,  # -- predefined options for an `<input>`; not displayed --
        "dialog": RemovedPhrasing,  # -- popup UI; hidden until opened, likely boilerplate --
        "head": RemovedPhrasing,  # -- document metadata; only reached when there's no `<body>` --
        "iframe": RemovedPhrasing,  # -- displays another document; its own content is not shown --
        # -- Inline XBRL hidden facts, contexts, and units. The HTML parser has no namespaces so
        # -- this matches the conventional `ix` prefix only, not another prefix bound to the same
        # -- Inline XBRL namespace.
        "ix:header": RemovedPhrasing,
        "noembed": RemovedPhrasing,  # -- obsolete; fallback content for `<embed>` --
        "noframes": RemovedPhrasing,  # -- obsolete; fallback content for frames --
        "object": RemovedPhrasing,  # -- content is fallback for when the object can't be shown --
        "select": RemovedPhrasing,  # -- form control; its option list is not document text --
        "svg": RemovedPhrasing,  # -- graphics; `<title>` and `<desc>` inside it are metadata --
        "textarea": RemovedPhrasing,  # -- form control; its content is the editable value --
        "title": RemovedPhrasing,  # -- document metadata; lands in `<body>` in malformed HTML --
        "video": RemovedPhrasing,  # -- content is fallback for browsers without video support --
        "xml": RemovedPhrasing,  # -- legacy "data island", like Office document-properties --
        # -- disclosure widget: `<summary>` is its heading, the rest is ordinary flow content --
        "details": Flow,
        "summary": Summary,
        # -- removed block --
        "hr": RemovedBlock,
        "nav": RemovedBlock,
        "template": RemovedBlock,
        # -- removed form-related --
        "form": RemovedBlock,
        "input": RemovedBlock,
    }
)
