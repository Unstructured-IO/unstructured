"""Opt-in materialization of authored form values for document extraction."""

import os
import re
from html import escape
from uuid import uuid4

from lxml import etree

from unstructured.logger import logger
from unstructured.partition.html.parser import create_html_parser

_XML_INCOMPATIBLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_TEXT_INPUT_TYPES = frozenset(
    (
        "text",
        "search",
        "email",
        "tel",
        "url",
        "number",
        "date",
        "time",
        "datetime-local",
        "month",
        "week",
    )
)


def _selected_labels(select: etree._Element) -> str:
    options = list(select.iter("option"))
    selected = [option for option in options if "selected" in option.attrib]
    try:
        size = int(select.get("size", "1"))
    except ValueError:
        size = 1
    if "multiple" not in select.attrib:
        if selected:
            selected = selected[-1:]
        elif size <= 1:
            selected = [
                option
                for option in options
                if "disabled" not in option.attrib
                and not any(
                    "disabled" in group.attrib for group in option.iterancestors("optgroup")
                )
            ][:1]
        if (
            size <= 1
            and selected
            and selected[0] is options[0]
            and options[0].getparent() is select
            and options[0].get("value") == ""
        ):
            return ""
    return "; ".join(
        " ".join((option.get("label") or "".join(option.itertext())).split()) for option in selected
    )


def materialize_form_values(html: str, *, preserve_controls: bool = False) -> str:
    """Replace form controls with static text while preserving their place in the document.

    Only authored values are available; script state, placeholder prompts, passwords and
    non-text controls are not extracted. The source HTML is unchanged. Reparse the serialized
    result with the chosen partitioner so replacement tags receive its normal element classes.
    """
    huge_tree = os.environ.get("UNSTRUCTURED_HTML_HUGE_TREE", "").lower() in ("1", "true", "yes")
    parser = create_html_parser(huge_tree=huge_tree)
    try:
        root = etree.fromstring(html, parser)
    except ValueError:
        root = etree.fromstring(html.encode("utf-8"), parser)
    if any(entry.message.startswith("Excessive depth in document") for entry in parser.error_log):
        message = "HTML exceeded the parser's depth limit. Extracted content may be incomplete."
        if not huge_tree:
            message += " For trusted inputs only, you can set UNSTRUCTURED_HTML_HUGE_TREE=1."
        logger.warning(message)
    if root is None:
        return html
    for node in list(root.iter("form", "label", "input", "textarea", "select")):
        if any("hidden" in ancestor.attrib for ancestor in (node, *node.iterancestors())):
            text = ""
        elif node.tag in {"form", "label"}:
            if not preserve_controls:
                node.tag = "div" if node.tag == "form" else "span"
            continue
        elif node.tag == "input" and preserve_controls:
            if node.get("type", "text").lower() in {
                "password",
                "hidden",
                "file",
                "button",
                "submit",
                "reset",
                "image",
            }:
                node.attrib.pop("value", None)
            elif "value" in node.attrib:
                node.set("value", _XML_INCOMPATIBLE.sub(" ", node.attrib["value"]))
            continue
        elif node.tag == "input":
            text = (
                node.get("value", "")
                if node.get("type", "text").lower() in _TEXT_INPUT_TYPES
                else ""
            )
        elif node.tag == "select":
            text = _selected_labels(node)
        else:
            text = "".join(node.itertext())
        text = _XML_INCOMPATIBLE.sub(" ", text)
        node.tag = "span"
        for key in list(node.attrib):
            if key not in {"id", "class"} and not (preserve_controls and key == "name"):
                del node.attrib[key]
        node[:] = []
        if next(node.iterancestors("pre"), None) is not None:
            node.text = text
        elif not text:
            node.text = " "
        else:
            previous = node.getprevious()
            parent = node.getparent()
            before = (
                previous.tail if previous is not None else parent.text if parent is not None else ""
            )
            prefix = "" if before and before[-1] in "$£€¥" else " "
            suffix = "" if (node.tail or "").startswith((".", ",", "!", "?", ":")) else " "
            node.text = prefix + text + suffix

    # HTML serialization percent-encodes URI attributes. Restore their escaped values
    # without decoding any percent escapes originally present in the document.
    marker = uuid4().hex
    urls: list[str] = []
    for element in root.iter():
        for name in ("href", "src", "action", "cite", "longdesc", "usemap"):
            value = element.get(name)
            if value:
                element.set(name, f"{marker}{len(urls)}_")
                urls.append(escape(value, quote=True))
    serialized = etree.tostring(root, encoding="unicode", method="html")
    return re.sub(marker + r"(\d+)_", lambda m: urls[int(m[1])], serialized)
