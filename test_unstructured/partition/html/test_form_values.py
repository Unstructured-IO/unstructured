from types import SimpleNamespace

import pytest
from lxml import etree

from unstructured.partition.html import forms, partition_html


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_opt_in_extracts_authored_form_labels_and_values(version):
    html = (
        '<body class="Document"><div class="Page"><form>'
        '<p class="NarrativeText"><label>Name: <input value="Ada"></label></p>'
        '<p class="NarrativeText">Country: <select><option>France</option>'
        "<option selected>Japan</option></select></p>"
        '<p class="NarrativeText">Notes: <textarea>Use clear words.</textarea></p>'
        "</form></div></body>"
    )

    elements = partition_html(
        text=html, include_form_values=True, html_parser_version=version, languages=["eng"]
    )

    text = " ".join(" ".join(e.text for e in elements if e.text).split())
    assert text == "Name: Ada Country: Japan Notes: Use clear words."


def test_forms_remain_excluded_by_default():
    elements = partition_html(
        text='<div>Before<form><label>Name<input value="Ada"></label></form>After</div>',
        languages=["eng"],
    )

    assert all("Ada" not in e.text and "Name" not in e.text for e in elements)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("text", "Ada"),
        ("email", "ada@example.com"),
        ("search", "query"),
        ("tel", "+1 555 0100"),
        ("url", "https://example.com"),
        ("number", "42.5"),
        ("date", "2026-11-21"),
    ],
)
def test_textual_input_values_are_retained(kind, value):
    elements = partition_html(
        text=f'<p>Field: <input type="{kind}" value="{value}"></p>',
        include_form_values=True,
        languages=["eng"],
    )

    assert elements[0].text == f"Field: {value}"


def test_values_containing_markup_stay_text():
    elements = partition_html(
        text='<p>Example: <input value="&lt;safe&gt;"></p>',
        include_form_values=True,
        languages=["eng"],
    )

    assert elements[0].text == "Example: <safe>"


@pytest.mark.parametrize("kind", ["password", "hidden", "file", "submit", "reset", "button"])
def test_nontext_controls_do_not_expose_value_attributes(kind):
    elements = partition_html(
        text=f'<p>Field: <input type="{kind}" value="Never expose"></p>',
        include_form_values=True,
        languages=["eng"],
    )

    assert [e.text for e in elements] == ["Field:"]


@pytest.mark.parametrize(
    ("select", "expected"),
    [
        (
            "<select><option disabled>Unavailable</option><option>First usable</option></select>",
            "First usable",
        ),
        ("<select><option selected>First</option><option selected>Last</option></select>", "Last"),
        (
            "<select multiple><option selected>A</option><option>B</option>"
            "<option selected>C</option></select>",
            "A; C",
        ),
        (
            "<select><optgroup disabled><option>A</option></optgroup>"
            '<option label="Label">Value</option></select>',
            "Label",
        ),
        ('<select size="invalid"><option>First</option><option>Second</option></select>', "First"),
    ],
)
def test_select_extracts_the_selected_label_instead_of_the_entire_option_list(select, expected):
    elements = partition_html(
        text=f"<p>Choice: {select}</p>", include_form_values=True, languages=["eng"]
    )

    assert elements[0].text == f"Choice: {expected}"


def test_hidden_forms_and_controls_are_not_materialized():
    html = (
        '<div>Before<form hidden><label>Secret<input value="hidden form"></label></form>'
        '<p>Visible <input hidden value="hidden input"></p>After</div>'
    )

    elements = partition_html(text=html, include_form_values=True, languages=["eng"])

    text = " ".join(e.text for e in elements)
    assert "Visible" in text
    assert "Secret" not in text
    assert "hidden" not in text


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("setting", ["0", "1"])
def test_form_materialization_uses_the_configured_parser_limits(version, setting, monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", setting)
    original_factory = forms.create_html_parser
    parser_settings = []

    def record_parser_settings(*, huge_tree):
        parser_settings.append(huge_tree)
        return original_factory(huge_tree=huge_tree)

    monkeypatch.setattr(forms, "create_html_parser", record_parser_settings)

    elements = partition_html(
        text=(
            '<body class="Document"><div class="Page">'
            '<p class="NarrativeText">Field: <input value="Ada"></p></div></body>'
        ),
        include_form_values=True,
        html_parser_version=version,
        languages=["eng"],
    )

    assert " ".join(" ".join(e.text for e in elements if e.text).split()) == "Field: Ada"
    assert parser_settings == [setting == "1"]


@pytest.mark.parametrize("setting", ["0", "1"])
def test_form_materialization_preserves_first_parse_diagnostics(setting, monkeypatch, caplog):
    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", setting)

    class ParserWithDiagnostic(etree.HTMLParser):
        @property
        def error_log(self):
            return [SimpleNamespace(message="Excessive depth in document (synthetic diagnostic)")]

    monkeypatch.setattr(
        forms, "create_html_parser", lambda **kwargs: ParserWithDiagnostic(**kwargs)
    )

    elements = partition_html(
        text='<p>Field: <input value="Ada"></p>',
        include_form_values=True,
        languages=["eng"],
    )

    assert elements[0].text == "Field: Ada"
    assert "Extracted content may be incomplete" in caplog.text
    assert ("UNSTRUCTURED_HTML_HUGE_TREE=1" in caplog.text) == (setting == "0")


def test_adjacent_inputs_keep_word_boundaries():
    html = '<p><label>Name<input value="Ada"><input value="Lovelace"></label></p>'
    result = partition_html(text=html, include_form_values=True, languages=["eng"])
    assert " ".join(result[0].text.split()) == "Name Ada Lovelace"


def test_v2_retains_form_control_types_and_checked_state():
    html = (
        '<body class="Document"><div class="Page"><form><label>Name<input value="Ada"></label>'
        '<input type="checkbox" checked><input type="checkbox">'
        '<input type="radio" checked><input type="radio"></form></div></body>'
    )
    default, enabled = [
        partition_html(
            text=html, include_form_values=flag, html_parser_version="v2", languages=["eng"]
        )
        for flag in (False, True)
    ]
    assert [(e.category, e.text) for e in enabled] == [(e.category, e.text) for e in default]
    tree = etree.HTML(forms.materialize_form_values(html, preserve_controls=True))
    assert tree.xpath("//form/label/input/@value") == ["Ada"]
    assert tree.xpath("//input[@checked]/@type") == ["checkbox", "radio"]
    assert tree.xpath("//input[@type and not(@checked)]/@type") == ["checkbox", "radio"]
    hidden = '<input type="password" value="secret">'
    assert "secret" not in forms.materialize_form_values(hidden, preserve_controls=True)


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<label for="n">Name</label><input id="n" value="Ada">', "Name Ada"),
        (
            '<label>First <input value="Ada"></label><label>Last <input value="Lovelace"></label>',
            "First Ada Last Lovelace",
        ),
        ('<input type="radio">Male<input type="radio">Female', "Male Female"),
        ('Before<input type="hidden">After', "Before After"),
        ('$<input value="5">.00', "$5.00"),
    ],
)
def test_control_boundaries(markup, expected):
    elements = partition_html(text=f"<p>{markup}</p>", include_form_values=True, languages=["eng"])
    assert [e.text for e in elements] == [expected]


def test_link_urls_are_unchanged_by_form_extraction():
    url = "https://example.com/my report é.pdf"
    for enabled in (False, True):
        elements = partition_html(
            text=f'<p><a href="{url}">Report</a></p><input value="Ada">',
            include_form_values=enabled,
            languages=["eng"],
        )
        assert elements[0].metadata.link_urls == [url]


def test_authored_radio_and_select_attributes_survive():
    html = (
        '<input type="radio" value="large" checked>'
        '<select id="s" class="size"><option>Large</option></select>'
    )
    tree = etree.HTML(forms.materialize_form_values(html, preserve_controls=True))
    assert tree.xpath("//input/@value") == ["large"]
    assert tree.xpath("//span[@id='s']/@class") == ["size"]


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    "control",
    [
        '<input value="AB&#12;12">',
        "<textarea>AB\x0b12</textarea>",
        '<select><option label="AB&#22;12">Other</option></select>',
    ],
)
def test_form_values_replace_xml_incompatible_characters_with_spaces(version, control):
    html = (
        '<body class="Document"><div class="Page">'
        f'<p class="NarrativeText">Value: {control}</p></div></body>'
    )
    elements = partition_html(
        text=html, include_form_values=True, html_parser_version=version, languages=["eng"]
    )
    assert " ".join(" ".join(e.text for e in elements).split()) == "Value: AB 12"


@pytest.mark.parametrize("attrs", ["selected disabled", ""])
def test_placeholder_is_not_a_selected_value(attrs):
    html = (
        f'<p>Country<select><option value="" {attrs}>Select a country</option>'
        "<option>Japan</option></select></p>"
    )
    elements = partition_html(text=html, include_form_values=True, languages=["eng"])
    assert [e.text for e in elements] == ["Country"]


def test_v2_keeps_names_on_materialized_controls():
    html = '<select name="s"><option>A</option></select><textarea name="t">B</textarea>'
    tree = etree.HTML(forms.materialize_form_values(html, preserve_controls=True))
    assert tree.xpath("//span/@name") == ["s", "t"]


def test_form_values_can_make_main_extractable():
    html = '<p>Outside</p><main><form><input value="Inside"></form></main>'
    elements = partition_html(text=html, include_form_values=True, languages=["eng"])
    assert [e.text for e in elements] == ["Inside"]


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("tag", ["s", "strike"])
def test_struck_paragraph_is_removed_before_form_materialization(version, tag):
    html = (
        '<body class="Document"><div class="Page">'
        f'<{tag}><p class="NarrativeText">Withdrawn</p></{tag}>'
        '<p class="NarrativeText">Current <input value="Ada"></p></div></body>'
    )
    elements = partition_html(
        text=html,
        include_form_values=True,
        skip_strikethrough=True,
        html_parser_version=version,
        languages=["eng"],
    )
    assert " ".join(" ".join(e.text for e in elements).split()) == "Current Ada"
