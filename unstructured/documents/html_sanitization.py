"""Central HTML output-sanitization policy for the ontology (v2) HTML path.

`unstructured` renders untrusted document content into HTML in two places:

* ``OntologyElement.to_html`` (``documents/ontology.py``), which fills
  ``ElementMetadata.text_as_html``. Some callers return this value to clients
  verbatim, so it must be safe on its own.
* ``elements_to_html`` (``partition/html/convert.py``), which assembles a full
  HTML document from a list of elements.

Both used to interpolate attacker-controlled text, attribute names, attribute
values, and URL schemes with no output encoding, allowing stored XSS
(GHSA-v5mq-3xhg-98m9). This module is the single source of truth for the
sanitization policy shared by both paths:

* an allowlist of HTML tags we ever legitimately emit,
* an allowlist of attribute names (event-handler ``on*`` attributes are never
  allowed, killing ``onerror``/``onload``/``onmouseover``),
* a URL-scheme allowlist for URL-bearing attributes (``href``/``src``/...),
  which drops ``javascript:`` / ``vbscript:`` and permits ``data:`` only for
  raster image MIME types on ``img[src]``.

The emitter (``ontology.py``) uses the lightweight filters here plus
``html.escape`` to make ``text_as_html`` safe on its own; ``elements_to_html``
additionally runs the assembled document through :func:`sanitize_html_fragment`
(``nh3``) as defense-in-depth that also covers attributes it injects itself
(e.g. ``href`` from ``metadata.url``).
"""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Iterator, cast

import nh3
from lxml import etree
from lxml.html import fragment_fromstring

if TYPE_CHECKING:
    from lxml.html import HtmlElement

# -- Tags the ontology / convert paths legitimately emit. Anything outside this
# -- set (``<script>``, ``<iframe>``, ...) is dropped/neutralized. --
ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        # layout / structural
        "body",
        "div",
        "section",
        "header",
        "footer",
        "aside",
        "nav",
        "figure",
        "figcaption",
        "hr",
        "br",
        # text
        "span",
        "p",
        "blockquote",
        "pre",
        "address",
        "time",
        "mark",
        "ins",
        "del",
        "cite",
        "sub",
        "sup",
        "b",
        "i",
        "s",
        "strong",
        "em",
        "u",
        "small",
        "abbr",
        "q",
        "kbd",
        "var",
        "samp",
        "dfn",
        "code",
        # headings
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        # lists
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        # tables
        "table",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "colgroup",
        "col",
        "tr",
        "td",
        "th",
        # links / media
        "a",
        "img",
        "svg",
        "audio",
        "video",
        # forms
        "form",
        "input",
        "label",
        "button",
        # misc content
        "math",
        "meta",
    }
)

# -- Attribute names carrying a URL; their values are scheme-filtered. Keep this
# -- list broader than the attributes we currently allow so newly-allowed URL
# -- attributes are scheme-checked by default. --
URL_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "action",
        "cite",
        "data-src",
        "formaction",
        "href",
        "poster",
        "src",
        "srcset",
        "xlink:href",
    }
)

# -- Data URLs are only needed for embedded image bytes. SVG is intentionally
# -- excluded because SVG documents can carry active content in some render
# -- contexts. --
ALLOWED_DATA_IMAGE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/x-icon",
    }
)

# -- Inline CSS is untrusted too. Keep only inert presentation properties that
# -- preserve existing table/background formatting and reject layout/overlay
# -- controls like position/inset/z-index.
ALLOWED_CSS_PROPERTIES: frozenset[str] = frozenset(
    {
        "background-color",
        "border",
        "border-bottom",
        "border-collapse",
        "border-color",
        "border-left",
        "border-right",
        "border-style",
        "border-top",
        "border-width",
        "color",
        "font-style",
        "font-weight",
        "text-align",
        "text-decoration",
        "vertical-align",
        "white-space",
    }
)

# -- Attributes allowed on every tag. --
_GLOBAL_ATTRIBUTES: frozenset[str] = frozenset(
    {"class", "id", "style", "title", "dir", "lang", "role", "name", "align"}
)

# -- Per-tag attributes in addition to the global set. --
_TAG_ATTRIBUTES: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "target", "rel"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "svg": frozenset({"src", "alt", "width", "height", "xlink:href"}),
    "audio": frozenset({"src", "controls"}),
    "video": frozenset({"src", "controls", "poster", "width", "height"}),
    "input": frozenset({"type", "checked", "value", "placeholder"}),
    "td": frozenset({"colspan", "rowspan", "headers", "scope"}),
    "th": frozenset({"abbr", "colspan", "rowspan", "headers", "scope"}),
    "ol": frozenset({"start", "type"}),
    "label": frozenset({"for"}),
    "meta": frozenset({"charset", "content"}),
    "time": frozenset({"datetime"}),
}

# -- Attribute-name prefixes allowed on any tag (data-page-number, aria-*, ...). --
_GENERIC_ATTRIBUTE_PREFIXES: frozenset[str] = frozenset({"data-", "aria-"})

# -- URL schemes permitted on URL-bearing attributes. ``data`` is permitted here
# -- but further restricted to raster image MIME types on ``img[src]`` by
# -- :func:`is_safe_url` / the nh3 attribute filter; relative URLs (no scheme)
# -- are always allowed. --
ALLOWED_URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel", "data"})

# -- Valid HTML/XML attribute name (prevents attribute-name breakout on emit). --
_ATTRIBUTE_NAME_RE = re.compile(r"^[a-zA-Z_:][-a-zA-Z0-9_:.]*$")

# -- Matches a leading ``scheme:`` ignoring surrounding whitespace and embedded
# -- control chars that browsers strip (e.g. ``java\tscript:``). --
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):")

_REQUIRED_BLANK_TARGET_REL_VALUES: frozenset[str] = frozenset({"noopener", "noreferrer"})

# nh3 emits double-quoted values. Quotes in names are data, and a quoted value
# is consumed as a unit even if it contains characters that resemble markup.
_HTML_SPACE = r"[\t\n\f\r ]"
_NH3_ATTRIBUTE = r"""[^\t\n\f\r />=]++(?:="[^"]*+")?"""
_NH3_START_TAG_RE = re.compile(
    rf"<(?P<tag>[a-zA-Z][a-zA-Z0-9:-]*)(?P<attrs>(?:{_HTML_SPACE}+{_NH3_ATTRIBUTE})*+)"
    rf"{_HTML_SPACE}*>"
)
_NH3_ATTRIBUTE_RE = re.compile(
    rf"""{_HTML_SPACE}+(?P<name>[^\t\n\f\r />=]++)(?:="(?P<value>[^"]*+)")?"""
)

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", flags=re.DOTALL)
_CSS_UNSAFE_VALUE_RE = re.compile(
    r"(@import|expression\s*\(|url\s*\(|javascript:|vbscript:|data:|-moz-binding|behavior\s*:)",
    flags=re.IGNORECASE,
)


def _normalize_url(value: str) -> str:
    """Lower-case and strip whitespace/control chars a browser would ignore."""
    return re.sub(r"[\x00-\x20]+", "", value).lower()


def is_data_url(value: str) -> bool:
    """Recognize the data scheme using the shared output-sanitization normalization.

    Inspect only the scheme to avoid copying a potentially large embedded payload.
    """
    return _normalize_url(value[: value.find(":") + 1]) == "data:"


def _normalized_tag_and_attribute(
    tag_name: str | None = None,
    attribute_name: str | None = None,
) -> tuple[str | None, str | None]:
    tag = tag_name.strip().lower() if tag_name else None
    attribute = attribute_name.strip().lower() if attribute_name else None
    return tag, attribute


def _is_allowed_data_image_url(
    normalized_value: str,
    *,
    tag_name: str | None = None,
    attribute_name: str | None = None,
) -> bool:
    tag, attribute = _normalized_tag_and_attribute(tag_name, attribute_name)
    if tag != "img" or attribute != "src":
        return False
    if not normalized_value.startswith("data:") or "," not in normalized_value:
        return False
    media_type = normalized_value[5:].split(",", 1)[0].split(";", 1)[0]
    return media_type in ALLOWED_DATA_IMAGE_MIME_TYPES


def is_safe_url(
    value: str,
    *,
    tag_name: str | None = None,
    attribute_name: str | None = None,
) -> bool:
    """True if ``value`` is safe to keep in a URL-bearing attribute.

    Relative URLs (no scheme) are allowed. Absolute URLs are allowed only for
    :data:`ALLOWED_URL_SCHEMES`, and ``data:`` is further narrowed to raster
    image MIME types on ``img[src]`` so embedded base64 images survive while
    SVG / HTML / JavaScript data documents are rejected.
    """
    normalized = _normalize_url(value)
    match = _SCHEME_RE.match(normalized)
    if match is None:
        # -- no scheme -> relative URL (or a fragment/anchor); safe --
        return True
    scheme = match.group(1)
    if scheme not in ALLOWED_URL_SCHEMES:
        return False
    if scheme == "data":
        return _is_allowed_data_image_url(
            normalized,
            tag_name=tag_name,
            attribute_name=attribute_name,
        )
    return True


def is_event_handler_attribute(name: str) -> bool:
    """True for ``on*`` event-handler attribute names (onerror, onload, ...)."""
    return name.strip().lower().startswith("on")


def _is_allowed_attribute_for_tag(name: str, tag_name: str | None) -> bool:
    lowered = name.lower()
    if any(lowered.startswith(prefix) for prefix in _GENERIC_ATTRIBUTE_PREFIXES):
        return True

    allowed_attributes = set(_GLOBAL_ATTRIBUTES)
    if tag_name:
        allowed_attributes.update(_TAG_ATTRIBUTES.get(tag_name.strip().lower(), frozenset()))
    return lowered in allowed_attributes


def _link_rel_with_required_values(value: object | None) -> str:
    existing_values = re.findall(r"[^\t\n\f\r ]+", str(value or ""))
    existing_lowered = {rel.lower() for rel in existing_values}
    missing_values = [
        rel for rel in sorted(_REQUIRED_BLANK_TARGET_REL_VALUES) if rel not in existing_lowered
    ]
    return " ".join([*existing_values, *missing_values])


def sanitize_style_attribute(value: object) -> str:
    """Return a style attribute containing only safe presentation declarations."""
    style = _CSS_COMMENT_RE.sub("", str(value))
    safe_declarations: list[str] = []
    for declaration in style.split(";"):
        if ":" not in declaration:
            continue
        raw_property, raw_value = declaration.split(":", 1)
        property_name = raw_property.strip().lower()
        property_value = " ".join(raw_value.strip().split())
        if property_name not in ALLOWED_CSS_PROPERTIES:
            continue
        if not property_value or _CSS_UNSAFE_VALUE_RE.search(property_value):
            continue
        safe_declarations.append(f"{property_name}: {property_value}")
    return "; ".join(safe_declarations)


def sanitize_attributes(
    attributes: dict[str, object],
    tag_name: str | None = None,
) -> dict[str, object]:
    """Filter an attribute mapping for safe emission (does NOT html-escape).

    Drops event-handler (``on*``) attributes, attribute names that aren't valid
    HTML attribute names, attributes not allowed for ``tag_name``, and URL-bearing
    attributes whose value uses an unsafe scheme. Values are returned unchanged;
    the emitter is responsible for ``html.escape``-ing them so escaping happens
    exactly once.
    """
    safe: dict[str, object] = {}
    for key, value in attributes.items():
        name = str(key).strip()
        lowered = name.lower()
        if is_event_handler_attribute(lowered):
            continue
        if not _ATTRIBUTE_NAME_RE.match(name):
            continue
        if not _is_allowed_attribute_for_tag(name, tag_name):
            continue
        if lowered == "style":
            sanitized_style = sanitize_style_attribute(value)
            if not sanitized_style:
                continue
            safe[name] = sanitized_style
            continue
        if lowered in URL_ATTRIBUTES and value is not None:
            candidate = value[0] if isinstance(value, list) and value else value
            if isinstance(candidate, str) and not is_safe_url(
                candidate,
                tag_name=tag_name,
                attribute_name=lowered,
            ):
                continue
        safe[name] = value

    if (tag_name or "").strip().lower() == "a" and str(safe.get("target", "")).lower() == "_blank":
        safe["rel"] = _link_rel_with_required_values(safe.get("rel"))

    return safe


def is_safe_tag(tag_name: str | None) -> bool:
    """True if ``tag_name`` is in the emit allowlist."""
    return bool(tag_name) and tag_name.strip().lower() in ALLOWED_TAGS


# -- Tags removed together with their content, as nh3 does by default. Other disallowed tags are
# -- unwrapped: the tag goes and its text and children stay. --
_CONTENT_DROPPED_TAGS: frozenset[str] = frozenset({"script", "style"})

# -- An HTML parser honours a self-closing `/>` only on void and foreign (`svg`, `math`) elements;
# -- on anything else it opens the element and wraps whatever follows. `tr`, `td` and `th` are kept
# -- here because `HtmlTable` emits them that way and the next row or cell closes them. --
_SELF_CLOSING_OK: frozenset[str] = frozenset(
    {"br", "col", "hr", "img", "input", "meta", "math", "svg", "td", "th", "tr"}
)


# -- lxml's HTML parser accepts characters its XML text setters reject. --
_XML_INVALID_TEXT_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def sanitize_html_tree(root: HtmlElement) -> None:
    """Apply the tag, attribute and URL-scheme allowlists to an `lxml` tree, in place.

    For callers that already hold a parsed tree and serialize it themselves, where re-parsing with
    :func:`sanitize_html_fragment` would change the parse (html5ever moves stray text out of a
    `<table>`, and drops a bare `<tr>` fragment). `script` and `style` go with their content,
    comments and processing instructions go, and any other disallowed tag is unwrapped, keeping its
    text and children. `root` must itself be an allowed tag.

    The tree is rebuilt in one pass so the cost stays linear in the input; unwrapping element by
    element with `drop_tag()` or `etree.strip_tags` is quadratic in the number of unwrapped tags.
    """
    if not isinstance(root.tag, str) or not is_safe_tag(root.tag):
        raise ValueError(f"cannot sanitize a tree rooted at a disallowed tag: {root.tag!r}")

    def copy_allowed(source: HtmlElement) -> HtmlElement:
        tag = cast(str, source.tag)
        target = root.makeelement(tag, {})
        for name, value in sanitize_attributes(dict(source.items()), tag).items():
            try:
                target.attrib[name] = str(value)
            except ValueError:
                continue  # -- lxml refuses control characters in a value; drop the attribute --
        return target

    out_root = copy_allowed(root)
    texts: dict[HtmlElement, list[str]] = {}
    tails: dict[HtmlElement, list[str]] = {}
    # -- the kept element that receives content at each open level --
    parents: list[HtmlElement] = [out_root]

    def append_text(value: str | None) -> None:
        if not value:
            return
        parent = parents[-1]
        # -- `len()` of an lxml element counts its children one by one, which made this pass
        # -- quadratic in the rows of a large table; `[-1]` reaches the last child directly --
        try:
            last_child = parent[-1]
        except IndexError:
            texts.setdefault(parent, []).append(value)
        else:
            tails.setdefault(last_child, []).append(value)

    # -- a plain child walk: `etree.iterwalk` skips comments and processing instructions, and with
    # -- them the tail text that follows each one --
    append_text(root.text)
    walk: list[tuple[Iterator[HtmlElement], HtmlElement, bool]] = [(iter(root), root, False)]
    while walk:
        children, source, unwrapped = walk[-1]
        child = next(children, None)
        if child is None:
            walk.pop()
            if source is not root:
                parents.pop()
                append_text(" " + (source.tail or "") if unwrapped else source.tail)
            continue
        tag = child.tag
        if not isinstance(tag, str) or tag.lower() in _CONTENT_DROPPED_TAGS:
            append_text(child.tail)
        elif is_safe_tag(tag):
            kept = copy_allowed(child)
            parents[-1].append(kept)
            parents.append(kept)
            append_text(child.text)
            walk.append((iter(child), child, False))
        else:
            # -- pad so unwrapped text stays apart from its neighbours, as separate nodes were
            append_text(" " + (child.text or ""))
            parents.append(parents[-1])
            walk.append((iter(child), child, True))

    for element in out_root.iter():
        if element in texts:
            element.text = _XML_INVALID_TEXT_RE.sub(" ", "".join(texts[element]))
        if element in tails:
            element.tail = _XML_INVALID_TEXT_RE.sub(" ", "".join(tails[element]))

    tail = _XML_INVALID_TEXT_RE.sub(" ", root.tail) if root.tail is not None else None
    root.clear()
    root.tail = tail
    root.attrib.update(out_root.attrib)
    root.text = out_root.text
    root.extend(list(out_root))


# -- libxml2 checks each attribute against the others on its tag, so parse time is quadratic in the
# -- attribute count of one tag; real markup is far below this cap. A tag runs from `<` to the
# -- first `>` outside a quoted value, so a `>` inside a value does not hide the attributes after
# -- it. Quotes are matched one character at a time and an unterminated quote runs to the end of
# -- the text, so the scan is linear. --
_MAX_ATTRIBUTES_PER_TAG = 512
_START_TAG = re.compile(r"""<(?:[^>"']|"[^"]*"?|'[^']*'?)*""")
_ATTRIBUTE = re.compile(r"""[^\s"'<>/=]+(?:\s*=\s*(?:"[^"]*"?|'[^']*'?|[^\s"'>]*))?""")


def _has_oversized_tag(html_text: str) -> bool:
    # -- each attribute takes at least two characters, a separator and a name --
    return any(
        len(tag) > 2 * _MAX_ATTRIBUTES_PER_TAG
        and len(_ATTRIBUTE.findall(tag, 1)) > _MAX_ATTRIBUTES_PER_TAG
        for tag in map(re.Match.group, _START_TAG.finditer(html_text))
    )


def sanitize_html_markup(html_text: str) -> str:
    """Sanitize an HTML fragment with :func:`sanitize_html_tree` and serialize it with `lxml`.

    Unlike :func:`sanitize_html_fragment` this keeps the `lxml` parse and the serialization
    `HtmlTable` uses, so a clean table keeps its markup (html5ever would insert `<tbody>`), and the
    result is stable when sanitized again. It never raises: markup it cannot process is returned
    as escaped text.
    """
    if not html_text.strip():
        return html_text
    if _has_oversized_tag(html_text):
        return html.escape(html_text, quote=False)
    try:
        container = fragment_fromstring(html_text, create_parent="div")
        sanitize_html_tree(container)
        for element in container.iter():
            if element.tag not in _SELF_CLOSING_OK and len(element) == 0 and not element.text:
                element.text = ""  # -- serialize `<a></a>`, never `<a/>` --
        text = html.escape(container.text or "", quote=False)
        # -- `etree.tostring` (XML method) is what `HtmlTable.html` emits, e.g. `<td/>`, so
        # -- partitioner output round-trips through JSON unchanged --
        return text + "".join(etree.tostring(child, encoding=str) for child in container)
    except (etree.ParserError, ValueError, AssertionError):
        # -- fail closed: markup lxml cannot process is emitted as inert text --
        return html.escape(html_text, quote=False)


def _nh3_attribute_filter(tag: str, attribute: str, value: str) -> str | None:
    """nh3 per-attribute hook: drop event handlers and unsafe URL values."""
    if is_event_handler_attribute(attribute):
        return None
    if attribute.lower() == "style":
        return sanitize_style_attribute(value) or None
    if attribute.lower() in URL_ATTRIBUTES and not is_safe_url(
        value,
        tag_name=tag,
        attribute_name=attribute,
    ):
        return None
    return value


def _add_rel_to_blank_target_links(cleaned: str) -> str:
    """Add reverse-tabnabbing ``rel`` tokens to ``target="_blank"`` anchors only.

    nh3's ``link_rel`` would stamp ``rel`` onto *every* link, stripping the
    ``Referer`` header from ordinary same-tab navigation. Reverse tabnabbing is
    only a concern for new-tab links, so we scope the tokens to anchors that
    actually open a new browsing context and leave same-tab links untouched.
    """

    def add_rel(tag: re.Match[str]) -> str:
        original = tag[0]
        if tag["tag"] != "a":
            return original

        attributes = {
            attr["name"]: attr for attr in _NH3_ATTRIBUTE_RE.finditer(cleaned, *tag.span("attrs"))
        }
        target = attributes.get("target")
        if target is None or html.unescape(target["value"] or "").lower() != "_blank":
            return original

        rel = attributes.get("rel")
        if rel is None:
            return f'{original[:-1]} rel="{_link_rel_with_required_values(None)}">'

        value = rel["value"] or ""
        present = set(re.findall(r"[^\t\n\f\r ]+", html.unescape(value).lower()))
        missing = " ".join(sorted(_REQUIRED_BLANK_TARGET_REL_VALUES - present))
        if not missing:
            return original
        if rel["value"] is None:
            end = rel.end() - tag.start()
            return f'{original[:end]}="{missing}"{original[end:]}'
        end = rel.end("value") - tag.start()
        separator = " " if value else ""
        return f"{original[:end]}{separator}{missing}{original[end:]}"

    # Consume every start tag so an anchor inside another tag's attribute
    # value cannot be mistaken for an element. Only fixed tokens are inserted.
    return _NH3_START_TAG_RE.sub(add_rel, cleaned)


def sanitize_html_fragment(html_fragment: str) -> str:
    """Sanitize an assembled HTML fragment with ``nh3`` (defense-in-depth).

    Applies the shared tag/attribute/URL-scheme allowlists. Used on the final
    output of ``elements_to_html`` so that attributes injected outside the
    ontology emitter (e.g. an ``href`` built from ``metadata.url``) are also
    neutralized.
    """
    attributes: dict[str, set[str]] = {"*": set(_GLOBAL_ATTRIBUTES)}
    for tag, attrs in _TAG_ATTRIBUTES.items():
        attributes[tag] = set(attrs)
    cleaned = nh3.clean(
        html_fragment,
        tags=set(ALLOWED_TAGS),
        attributes=attributes,
        url_schemes=set(ALLOWED_URL_SCHEMES),
        generic_attribute_prefixes=set(_GENERIC_ATTRIBUTE_PREFIXES),
        filter_style_properties=set(ALLOWED_CSS_PROPERTIES),
        attribute_filter=_nh3_attribute_filter,
        # -- Scope reverse-tabnabbing `rel` tokens to `_blank` anchors ourselves
        # -- rather than letting nh3 add them to every link (which would strip
        # -- the Referer header from same-tab navigation). --
        link_rel=None,
        strip_comments=True,
    )
    return _add_rel_to_blank_target_links(cleaned)
