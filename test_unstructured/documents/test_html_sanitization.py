"""Unit tests for the shared HTML output-sanitization policy (GHSA-v5mq-3xhg-98m9)."""

import html
import time

import pytest
from lxml import etree
from lxml.html import fragment_fromstring

from test_unstructured.unit_utils import skip_if_parser_drops_control_characters
from unstructured.documents.html_sanitization import (
    ALLOWED_URL_SCHEMES,
    is_event_handler_attribute,
    is_safe_tag,
    is_safe_url,
    sanitize_attributes,
    sanitize_html_fragment,
    sanitize_html_markup,
    sanitize_html_tree,
    sanitize_style_attribute,
)


class DescribeIsSafeUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://example.com",
            "https://example.com/path?q=1",
            "mailto:user@example.com",
            "tel:+15551234",
            "/relative/path",
            "relative/path",
            "#anchor",
            "?query=only",
        ],
    )
    def it_allows_safe_urls(self, url: str):
        assert is_safe_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "  javascript:alert(1)",
            "java\tscript:alert(1)",
            "java\nscript:alert(1)",
            "vbscript:msgbox(1)",
            "data:text/html,<script>alert(1)</script>",
            "data:application/javascript,alert(1)",
            "file:///etc/passwd",
        ],
    )
    def it_rejects_dangerous_urls(self, url: str):
        assert is_safe_url(url) is False

    def it_only_permits_raster_image_data_uris_on_img_src(self):
        # -- data: is in the scheme allowlist but narrowed to raster img[src] so
        # -- base64 images survive while script-executable data URIs do not --
        assert "data" in ALLOWED_URL_SCHEMES
        assert (
            is_safe_url(
                "data:image/gif;base64,R0lGOD",
                tag_name="img",
                attribute_name="src",
            )
            is True
        )
        assert (
            is_safe_url(
                "data:image/svg+xml;base64,PHN2Zz4=",
                tag_name="img",
                attribute_name="src",
            )
            is False
        )
        assert (
            is_safe_url(
                "data:image/png;base64,iVBORw0KGgo=",
                tag_name="a",
                attribute_name="href",
            )
            is False
        )
        assert (
            is_safe_url(
                "data:text/html;base64,PHNjcmlwdD4=",
                tag_name="img",
                attribute_name="src",
            )
            is False
        )


class DescribeIsEventHandlerAttribute:
    @pytest.mark.parametrize("name", ["onerror", "onload", "onmouseover", "ONCLICK", " onfocus"])
    def it_detects_event_handlers(self, name: str):
        assert is_event_handler_attribute(name) is True

    @pytest.mark.parametrize("name", ["class", "href", "id", "data-src", "title"])
    def it_ignores_non_event_handlers(self, name: str):
        assert is_event_handler_attribute(name) is False


class DescribeIsSafeTag:
    @pytest.mark.parametrize("tag", ["div", "p", "a", "img", "table", "TD", "svg"])
    def it_allows_known_tags(self, tag: str):
        assert is_safe_tag(tag) is True

    @pytest.mark.parametrize("tag", ["script", "iframe", "object", "embed", "", None])
    def it_rejects_unknown_tags(self, tag):
        assert is_safe_tag(tag) is False


class DescribeSanitizeAttributes:
    def it_drops_event_handler_attributes(self):
        result = sanitize_attributes(
            {"onerror": "alert(1)", "onmouseover": "x", "class": "Foo"},
            tag_name="p",
        )
        assert result == {"class": "Foo"}

    def it_drops_url_attributes_with_unsafe_schemes(self):
        result = sanitize_attributes({"href": "javascript:alert(1)", "id": "x"}, tag_name="a")
        assert result == {"id": "x"}

    def it_keeps_url_attributes_with_safe_schemes(self):
        link_result = sanitize_attributes({"href": "https://example.com"}, tag_name="a")
        image_result = sanitize_attributes({"src": "/img.png"}, tag_name="img")
        assert link_result == {"href": "https://example.com"}
        assert image_result == {"src": "/img.png"}

    def it_keeps_raster_data_image_uris_on_img_src(self):
        result = sanitize_attributes({"src": "data:image/png;base64,AAAA"}, tag_name="img")
        assert result == {"src": "data:image/png;base64,AAAA"}

    def it_drops_data_image_uris_outside_img_src(self):
        result = sanitize_attributes({"href": "data:image/png;base64,AAAA"}, tag_name="a")
        assert result == {}

    def it_drops_svg_data_image_uris(self):
        result = sanitize_attributes({"src": "data:image/svg+xml;base64,PHN2Zz4="}, tag_name="img")
        assert result == {}

    def it_drops_malformed_attribute_names(self):
        # -- a name that isn't a valid HTML attribute name can't be emitted safely --
        result = sanitize_attributes({'x"><svg onload=alert(1)>': "y", "id": "ok"}, tag_name="p")
        assert result == {"id": "ok"}

    def it_drops_attributes_not_allowed_on_the_tag(self):
        result = sanitize_attributes(
            {
                "action": "https://example.com/submit",
                "class": "Form",
                "formaction": "https://example.com/button",
                "http-equiv": "refresh",
                "srcset": "https://example.com/a.png 1x",
            },
            tag_name="form",
        )
        assert result == {"class": "Form"}

    def it_allows_tag_specific_attributes(self):
        result = sanitize_attributes(
            {"colspan": "2", "rowspan": "3", "headers": "h1", "scope": "col"},
            tag_name="td",
        )
        assert result == {"colspan": "2", "rowspan": "3", "headers": "h1", "scope": "col"}

    def it_filters_inline_style_values(self):
        result = sanitize_attributes(
            {
                "style": (
                    "background-color: lightblue; position: fixed; inset: 0; "
                    "z-index: 9999; border: 1px solid black"
                )
            },
            tag_name="p",
        )
        assert result == {"style": "background-color: lightblue; border: 1px solid black"}

    def it_adds_noopener_noreferrer_for_blank_targets(self):
        result = sanitize_attributes(
            {"href": "https://example.com", "target": "_blank"},
            tag_name="a",
        )
        assert result == {
            "href": "https://example.com",
            "target": "_blank",
            "rel": "noopener noreferrer",
        }

    def it_does_not_html_escape_values(self):
        # -- escaping happens once, at emit time; values pass through untouched here --
        result = sanitize_attributes({"title": 'a & b < c "d"'}, tag_name="p")
        assert result == {"title": 'a & b < c "d"'}

    def it_scheme_filters_list_valued_url_attributes(self):
        result = sanitize_attributes({"href": ["javascript:alert(1)"]}, tag_name="a")
        assert result == {}


class DescribeSanitizeStyleAttribute:
    def it_keeps_safe_presentation_declarations(self):
        style = "background-color: lightblue; text-align: right; border-collapse: collapse"
        assert sanitize_style_attribute(style) == style

    def it_drops_layout_overlay_declarations(self):
        style = "position: fixed; inset: 0; z-index: 9999; color: red"
        assert sanitize_style_attribute(style) == "color: red"

    def it_drops_url_and_expression_values(self):
        style = "background-color: url(javascript:alert(1)); color: expression(alert(1))"
        assert sanitize_style_attribute(style) == ""


class DescribeSanitizeHtmlFragment:
    def it_preserves_all_table_row_group_tags(self):
        table = (
            "<table><thead><tr><th>H</th></tr></thead>"
            "<tbody><tr><td>B</td></tr></tbody>"
            "<tfoot><tr><td>F</td></tr></tfoot></table>"
        )

        assert sanitize_html_fragment(table) == table

    def it_strips_event_handlers(self):
        assert "onerror" not in sanitize_html_fragment('<img src="x" onerror="alert(1)">')
        assert "onmouseover" not in sanitize_html_fragment('<p onmouseover="alert(1)">hi</p>')

    def it_strips_javascript_hrefs(self):
        assert "javascript:" not in sanitize_html_fragment('<a href="javascript:alert(1)">x</a>')

    def it_removes_disallowed_tags(self):
        cleaned = sanitize_html_fragment("<script>alert(1)</script><p>ok</p>")
        assert "<script" not in cleaned
        assert "<p>" in cleaned or "ok" in cleaned

    def it_preserves_base64_image_sources(self):
        cleaned = sanitize_html_fragment('<img src="data:image/png;base64,iVBORw0KGgo=" alt="ok">')
        assert "data:image/png" in cleaned

    def it_preserves_avif_base64_image_sources(self):
        cleaned = sanitize_html_fragment('<img src="data:image/avif;base64,AAAAAA==" alt="ok">')
        assert "data:image/avif" in cleaned

    def it_drops_svg_data_image_sources(self):
        cleaned = sanitize_html_fragment(
            '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=" alt="bad">'
        )
        assert "data:image/svg" not in cleaned

    def it_drops_data_image_links(self):
        cleaned = sanitize_html_fragment('<a href="data:image/png;base64,AAAA">x</a>')
        assert "data:image/png" not in cleaned

    def it_drops_non_image_data_uris(self):
        cleaned = sanitize_html_fragment('<img src="data:text/html,<script>alert(1)</script>">')
        assert "data:text/html" not in cleaned
        assert "<script" not in cleaned

    def it_adds_noopener_noreferrer_to_links(self):
        cleaned = sanitize_html_fragment('<a href="https://example.com" target="_blank">x</a>')
        assert "noopener" in cleaned
        assert "noreferrer" in cleaned

    def it_does_not_add_rel_to_same_tab_links(self):
        # -- same-tab links must keep their Referer header (no unconditional rel) --
        cleaned = sanitize_html_fragment('<a href="https://example.com">x</a>')
        assert "rel=" not in cleaned
        assert "noreferrer" not in cleaned

    def it_does_not_duplicate_rel_on_blank_target_links(self):
        cleaned = sanitize_html_fragment(
            '<a href="https://example.com" target="_blank" rel="noopener noreferrer">x</a>'
        )
        assert cleaned.count("rel=") == 1

    def it_adds_missing_values_to_existing_rel_on_blank_target_links(self):
        cleaned = sanitize_html_fragment(
            '<a href="https://example.com" target="_blank" rel="nofollow">x</a>'
        )
        assert cleaned == (
            '<a href="https://example.com" target="_blank" rel="nofollow noopener noreferrer">x</a>'
        )

    def it_preserves_preformatted_newlines_when_adding_rel(self):
        """Adding rel preserves the text of adjacent preformatted blocks."""
        cleaned = sanitize_html_fragment('<pre>\n\n  code</pre><a target="_blank">x</a>')
        assert cleaned == '<pre>\n  code</pre><a target="_blank" rel="noopener noreferrer">x</a>'

    def it_splits_rel_values_on_html_whitespace(self):
        """A nonbreaking space is part of an HTML rel token."""
        cleaned = sanitize_html_fragment('<a target="_blank" rel="noopener&nbsp;next">x</a>')
        assert cleaned == '<a target="_blank" rel="noopener&nbsp;next noopener noreferrer">x</a>'

    @pytest.mark.parametrize(
        ("fragment", "expected"),
        [
            (
                '<table><p>Note</p><tr><td><a target="_blank">x</a></td></tr></table>',
                '<p>Note</p><table><tbody><tr><td><a target="_blank" rel="noopener noreferrer">'
                "x</a></td></tr></tbody></table>",
            ),
            (
                '<table><a href="/x" target="_blank">x</a></table>',
                '<a href="/x" target="_blank" rel="noopener noreferrer">x</a><table></table>',
            ),
            (
                '<svg><a href="/x" target="_blank">x</a></svg>',
                '<svg><a href="/x" target="_blank" rel="noopener noreferrer">x</a></svg>',
            ),
            (
                '<svg></p><a href="/x" target="_blank">x</a>',
                '<svg></svg><p></p><a href="/x" target="_blank" rel="noopener noreferrer">x</a>',
            ),
            (
                '<a href="/x" target="_blank" {x}rel="opener">x</a>',
                '<a href="/x" target="_blank" rel="noopener noreferrer">x</a>',
            ),
            (
                '<a href="/x" target="_blank">x</a><a href="/y" {x}target="_blank">y</a>',
                '<a href="/x" target="_blank" rel="noopener noreferrer">x</a><a href="/y">y</a>',
            ),
        ],
    )
    def it_updates_only_anchors_emitted_by_the_sanitizer(self, fragment, expected):
        """Base the rel update on the tags and attributes actually emitted by nh3."""
        assert sanitize_html_fragment(fragment) == expected

    def it_preserves_a_large_table_with_a_blank_target_link(self):
        """Keep adjacent markup when updating a single anchor in a large fragment."""
        rows = "<tr><td>One</td><td>Two</td></tr>" * 10_000
        table = f"<table><tbody>{rows}</tbody></table>"
        assert sanitize_html_fragment('<a target="_blank">x</a>' + table) == (
            '<a target="_blank" rel="noopener noreferrer">x</a>' + table
        )

    def it_filters_inline_styles(self):
        cleaned = sanitize_html_fragment(
            '<p style="position:fixed;inset:0;z-index:9999;color:red">x</p>'
        )
        assert "position" not in cleaned
        assert "inset" not in cleaned
        assert "z-index" not in cleaned
        assert "color:red" in cleaned

    def it_preserves_legitimate_table_formatting(self):
        cleaned = sanitize_html_fragment(
            '<table><tr><td colspan="2" style="border: 1px solid black;">A</td></tr></table>'
        )
        assert "<table" in cleaned
        assert 'colspan="2"' in cleaned
        assert "border" in cleaned


class DescribeSanitizeHtmlTree:
    """`sanitize_html_tree` applies the same allowlists to an `lxml` tree in place."""

    @staticmethod
    def _sanitized(html_text: str) -> str:
        root = fragment_fromstring(html_text)
        sanitize_html_tree(root)
        return etree.tostring(root, encoding=str)

    def it_strips_event_handler_attributes(self):
        html = self._sanitized(
            '<table><tr><th onclick="a()"><img src="x" onerror="alert(1)">'
            '<svg onload="alert(1)"></svg><span onmouseover="alert(1)">H</span></th></tr></table>'
        )
        assert "onclick" not in html
        assert "onerror" not in html
        assert "onload" not in html
        assert "onmouseover" not in html
        assert '<img src="x"/>' in html

    def it_strips_javascript_hrefs(self):
        html = self._sanitized(
            '<table><tr><td><a href="javascript:alert(1)">x</a></td></tr></table>'
        )
        assert "javascript:" not in html
        assert "<a>x</a>" in html

    def it_removes_script_and_style_elements_with_their_content(self):
        html = self._sanitized(
            "<table><tr><td>a<script>alert(1)</script>b<style>*{}</style>c</td></tr></table>"
        )
        assert html == "<table><tr><td>abc</td></tr></table>"

    def it_unwraps_other_disallowed_tags_and_keeps_their_text(self):
        html = self._sanitized(
            "<table><tr><td><iframe>x</iframe><object><b>y</b></object></td></tr></table>"
        )
        assert html == "<table><tr><td> x  <b>y</b> </td></tr></table>"

    def it_removes_comments(self):
        html = self._sanitized("<table><tr><td>a<!-- c -->b<?x y?>c</td></tr></table>")
        assert html == "<table><tr><td>abc</td></tr></table>"

    def it_keeps_structural_table_attributes(self):
        table = (
            '<table><tr><th scope="col" abbr="r" colspan="2" rowspan="2" data-k="1">R</th>'
            "</tr></table>"
        )
        assert self._sanitized(table) == table

    @skip_if_parser_drops_control_characters
    def it_replaces_xml_incompatible_characters_in_text_and_tails(self):
        """Keep words apart in cell text, inline tails and the root's own tail."""
        root = fragment_fromstring("<div><td>a\x01b<b>c</b>d\x16e</td>f\x1fg</div>")[0]

        sanitize_html_tree(root)

        assert etree.tostring(root, encoding=str) == "<td>a b<b>c</b>d e</td>f g"

    def it_preserves_xml_compatible_whitespace_and_unicode(self):
        """Keep valid whitespace and Unicode exactly as parsed."""
        cell = "<td>café\t雪\n<b>😀</b> \u00a0end</td>"
        assert self._sanitized(cell) == cell

    def it_refuses_a_root_with_a_disallowed_tag(self):
        with pytest.raises(ValueError, match="disallowed tag"):
            sanitize_html_tree(fragment_fromstring("<script>alert(1)</script>"))

    def it_sanitizes_a_table_in_time_linear_in_its_row_count(self):
        # -- `HtmlTable` sanitizes every table a CSV, TSV or XLSX file becomes, and pandas writes
        # -- each row on its own line, so every row is followed by a whitespace tail --
        def seconds_to_sanitize(row_count: int) -> float:
            rows = "".join(f"<tr><td>r{i}</td><td>{i}</td></tr>\n" for i in range(row_count))
            best = float("inf")
            for _ in range(3):
                root = fragment_fromstring(f"<table>\n{rows}</table>")
                start = time.perf_counter()
                sanitize_html_tree(root)
                best = min(best, time.perf_counter() - start)
            return best

        # -- 16 times the rows takes about 16 times as long when linear, 256 when quadratic --
        assert seconds_to_sanitize(80_000) < 48 * seconds_to_sanitize(5_000)


class DescribeSanitizeHtmlMarkup:
    def it_leaves_a_clean_table_byte_for_byte(self):
        table = (
            '<table><tr><th colspan="2">H</th></tr><tr><td>a &amp; b</td><td>c</td></tr></table>'
        )
        assert sanitize_html_markup(table) == table

    def it_is_idempotent(self):
        dirty = '<p>x<img src="x" onerror="alert(1)"><div class="Page" /></p>y'
        once = sanitize_html_markup(dirty)
        assert sanitize_html_markup(once) == once

    def it_keeps_inline_formatting_in_table_cells(self):
        table = (
            "<table><tr><td><strong>a</strong><em>b</em><u>c</u><b>d</b><i>e</i></td></tr></table>"
        )
        assert sanitize_html_markup(table) == table

    def it_keeps_leading_text_and_sibling_elements(self):
        assert sanitize_html_markup("a &lt; b<p>c</p>d<p>e</p>") == "a &lt; b<p>c</p>d<p>e</p>"

    def it_strips_script_vectors(self):
        cleaned = sanitize_html_markup(
            '<p onmouseover="a()">x<script>alert(1)</script>'
            '<a href="javascript:alert(1)">l</a><svg onload="alert(1)"></svg></p>'
        )
        assert cleaned == "<p>x<a>l</a><svg/></p>"

    def it_closes_empty_non_void_elements_explicitly(self):
        # -- an HTML parser opens `<a .../>`, so the text after the fragment would join the link --
        assert sanitize_html_markup('<a href="https://example.com"></a>x') == (
            '<a href="https://example.com"></a>x'
        )
        assert sanitize_html_markup("<table><tr><td>a</td><td/></tr></table>") == (
            "<table><tr><td>a</td><td/></tr></table>"
        )

    def it_keeps_unwrapped_text_apart_from_its_neighbours(self):
        cleaned = sanitize_html_markup(
            "<p><select><option>Yes</option><option>No</option></select></p>"
        )
        assert " ".join(cleaned.split()) == "<p> Yes No </p>"

    @pytest.mark.parametrize("markup", ["<html></html>", '<p title="a\x01b">x</p>'])
    def it_never_raises(self, markup: str):
        assert "<html" not in sanitize_html_markup(markup)

    def it_drops_an_attribute_lxml_cannot_store(self):
        assert sanitize_html_markup('<td title="a\x01b">x</td>') == "<td>x</td>"

    def it_unwraps_a_very_large_number_of_disallowed_tags(self):
        cleaned = sanitize_html_markup("<x>a</x>" * 200_000)

        assert "<x" not in cleaned
        assert cleaned.count("a") == 200_000

    def it_returns_blank_input_unchanged(self):
        assert sanitize_html_markup("  ") == "  "

    @pytest.mark.parametrize(
        "markup",
        [
            # -- plain --
            "<p " + " ".join(f'a{i}="x"' for i in range(60_000)) + ">x</p>",
            # -- a quoted `>` first: a scan ending at the first `>` misses the rest --
            '<p z=">" ' + " ".join(f'a{i}="x"' for i in range(60_000)) + ">x</p>",
            # -- tab-separated, valueless attributes --
            "<p\t" + "\t".join(f"a{i}" for i in range(60_000)) + ">x</p>",
            # -- newline-separated --
            "<p\n" + "\n".join(f"a{i}=1" for i in range(60_000)) + ">x</p>",
        ],
        ids=["plain", "quoted-gt-first", "tab-separated", "newline-separated"],
    )
    def it_escapes_a_tag_with_too_many_attributes_instead_of_parsing_it(
        self, markup: str, monkeypatch: pytest.MonkeyPatch
    ):
        def _parser_must_not_run(*args: object, **kwargs: object):
            raise RuntimeError("an oversized tag must not reach the lxml parser")

        monkeypatch.setattr(
            "unstructured.documents.html_sanitization.fragment_fromstring", _parser_must_not_run
        )

        cleaned = sanitize_html_markup(markup)

        assert cleaned == html.escape(markup, quote=False)

    def it_keeps_a_tag_with_an_ordinary_number_of_attributes(self):
        markup = '<td colspan="2" rowspan="1" title="a b c d e">x</td>'
        assert sanitize_html_markup(markup) == markup
