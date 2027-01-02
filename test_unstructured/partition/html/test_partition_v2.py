import pytest

from unstructured.partition.html import partition_html


def _by_text(elements):
    return {(e.text or ""): e for e in elements}


def test_category_depth_follows_heading_level_on_a_multi_level_page():
    """ML-1328 AC1/AC3: a heading's `category_depth` is its heading level (h1->0, h2->1, h3->2),
    and `parent_id` chains each subsection under its enclosing section heading."""
    # language=HTML
    html = """
    <body class="Document">
        <div class="Page" data-page-number="1">
            <h1 class="Title">Cost Share Summary</h1>
            <p class="NarrativeText">Intro paragraph.</p>
            <h2 class="Heading">Accumulation Period</h2>
            <p class="NarrativeText">Accumulation body.</p>
            <h2 class="Heading">Cost Share Summary Tables by Benefit</h2>
            <h3 class="Heading">How to read the Cost Share summary tables</h3>
            <p class="NarrativeText">How-to body.</p>
        </div>
    </body>
    """
    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)
    by_text = _by_text(elements)

    section = by_text["Cost Share Summary"]
    subsection_a = by_text["Accumulation Period"]
    subsection_b = by_text["Cost Share Summary Tables by Benefit"]
    sub_subsection = by_text["How to read the Cost Share summary tables"]

    # -- depth tracks heading level --
    assert section.metadata.category_depth == 0
    assert subsection_a.metadata.category_depth == 1
    assert subsection_b.metadata.category_depth == 1
    assert sub_subsection.metadata.category_depth == 2

    # -- parent_id chains section -> subsection -> sub-subsection --
    assert subsection_a.metadata.parent_id == section.id
    assert subsection_b.metadata.parent_id == section.id
    assert sub_subsection.metadata.parent_id == subsection_b.id

    # -- body text parents to its enclosing heading, not the page/column container --
    assert by_text["How-to body."].metadata.parent_id == sub_subsection.id

    # -- v2's defining behavior is preserved: every element keeps its text_as_html --
    assert all(e.metadata.text_as_html for e in elements)


def test_category_depth_does_not_change_with_multi_column_layout():
    """ML-1328 AC2: the same heading reads the same `category_depth` whether the page is single- or
    multi-column. Layout nesting (Page -> Column) must not bump the depth."""
    # language=HTML
    single_column = """
    <body class="Document">
        <div class="Page" data-page-number="1">
            <h1 class="Title">Introduction</h1>
            <h2 class="Heading">About</h2>
        </div>
    </body>
    """
    two_column = """
    <body class="Document">
        <div class="Page" data-page-number="1">
            <div class="Column">
                <h1 class="Title">Introduction</h1>
                <h2 class="Heading">About</h2>
            </div>
            <div class="Column">
                <h2 class="Heading">Contact</h2>
            </div>
        </div>
    </body>
    """
    single = _by_text(
        partition_html(text=single_column, html_parser_version="v2", unique_element_ids=False)
    )
    multi = _by_text(
        partition_html(text=two_column, html_parser_version="v2", unique_element_ids=False)
    )

    # -- identical depth across layouts: h1 -> 0, h2 -> 1 -- column wrapping is irrelevant --
    assert single["Introduction"].metadata.category_depth == 0
    assert multi["Introduction"].metadata.category_depth == 0
    assert single["About"].metadata.category_depth == 1
    assert multi["About"].metadata.category_depth == 1
    assert multi["Contact"].metadata.category_depth == 1


def test_alternative_image_text_can_be_included():
    # language=HTML
    html = """
    <div class="Page">
        <img src="my-logo.png" alt="ALT TEXT Logo"/>
    </div>
    """
    _, image_to_text_alt_mode = partition_html(
        text=html,
        image_alt_mode="to_text",
        html_parser_version="v2",
    )
    assert "ALT TEXT Logo" in image_to_text_alt_mode.text

    _, image_none_alt_mode = partition_html(
        text=html,
        image_alt_mode=None,
        html_parser_version="v2",
    )
    assert "ALT TEXT Logo" not in image_none_alt_mode.text


def test_alternative_image_text_can_be_included_when_nested_in_paragraph():
    # language=HTML
    html = """
    <div class="Page">
        <p class="Paragraph">
            <img src="my-logo.png" alt="ALT TEXT Logo"/>
        </p>
    </div>
    """
    _, paragraph_to_text_alt_mode = partition_html(
        text=html,
        image_alt_mode="to_text",
        html_parser_version="v2",
    )
    assert "ALT TEXT Logo" in paragraph_to_text_alt_mode.text

    _, paragraph_none_alt_mode = partition_html(
        text=html,
        image_alt_mode=None,
        html_parser_version="v2",
    )
    assert "ALT TEXT Logo" not in paragraph_none_alt_mode.text


def test_attr_and_html_inside_table_cell_is_kept():
    # language=HTML
    html = """
    <div class="Page">
        <table class="Table">
            <tbody>
                <tr>
                    <td colspan="2">
                        Some text
                    </td>
                    <td>
                        <input checked="" class="Checkbox" type="checkbox"/>
                    </td>
                </tr>
            </tbody>
        </table>
    </div>
    """
    page, table = partition_html(
        text=html,
        image_alt_mode="to_text",
        html_parser_version="v2",
    )

    assert (
        '<input checked="" class="Checkbox" type="checkbox"/>' in table.metadata.text_as_html
    )  # class is removed
    assert 'colspan="2"' in table.metadata.text_as_html


def test_html_comment_only_page_emits_no_text():
    html = '<div class="Page"><!-- hidden note --></div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == []


def test_html_comment_beside_a_paragraph_does_not_leak_into_the_page_text():
    # language=HTML
    html = """
    <div class="Page">
        <p class="NarrativeText">Visible</p>
        <!-- hidden note -->
        <p class="NarrativeText">Also visible</p>
    </div>
    """

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == ["Visible Also visible"]


def test_html_comment_inside_a_text_leaf_does_not_leak_into_its_text():
    html = '<div class="Page"><p class="NarrativeText">Visible<!-- hidden note --> text</p></div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == ["Visible text"]


def test_html_comment_between_text_pieces_does_not_split_a_word():
    html = '<div class="Page"><p class="NarrativeText">item<!-- -->s</p></div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == ["items"]


def test_html_comment_nested_in_collapsed_markup_does_not_leak_into_text_as_html():
    html = '<div class="Page"><span><b>Hi<!-- hidden note --></b></span></div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    text_as_html = [e.metadata.text_as_html for e in elements if e.text]
    assert text_as_html == ['<span class="UncategorizedText">&lt;b&gt;Hi&lt;/b&gt;</span>']


@pytest.mark.parametrize(
    "body",
    [
        '<p class="NarrativeText">a<!--HIDDEN-->b</p><!--HIDDEN-->'
        '<p class="NarrativeText">c<!--HIDDEN-->d</p>',
        '<p class="NarrativeText">a<!--HIDDEN--><!--HIDDEN-->b</p>',
        "<table><tr><!--HIDDEN--><td>a<!--HIDDEN-->b</td></tr><!--HIDDEN--></table>",
        "<ul><!--HIDDEN--><li>one</li><!--HIDDEN--><li>two<!--HIDDEN--></li></ul>",
        "<h1>Ti<!--HIDDEN-->tle</h1>",
        "<pre>a<!--HIDDEN-->b</pre>",
        '<!--[if IE]><p class="NarrativeText">HIDDEN</p><![endif]--><p class="NarrativeText">x</p>',
    ],
)
def test_html_comment_text_never_appears_in_text_or_text_as_html(body: str):
    html = f'<div class="Page">{body}</div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    emitted = [e.text or "" for e in elements] + [e.metadata.text_as_html or "" for e in elements]
    assert not any("HIDDEN" in text for text in emitted)


def test_html_comment_inside_an_attribute_value_or_script_body_is_kept():
    html = (
        '<div class="Page">'
        '<p class="NarrativeText" title="<!-- kept in attribute -->">t<!-- gone --></p>'
        "<script>var s='<!-- kept in script -->';</script>"
        "</div>"
    )

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    text_as_html = " ".join(e.metadata.text_as_html or "" for e in elements)
    assert "&lt;!-- kept in attribute --&gt;" in text_as_html
    assert "&lt;!-- kept in script --&gt;" in text_as_html
    assert "gone" not in text_as_html


@pytest.mark.parametrize("extra", ["", "<!-- unrelated -->"])
def test_bogus_html_comment_is_dropped_whether_or_not_the_page_has_a_regular_comment(extra: str):
    html = f'<div class="Page"><p class="NarrativeText">Visible</p><!hidden note>{extra}</div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == ["Visible"]
    assert [e.metadata.text_as_html for e in elements if e.text] == [
        '<p class="NarrativeText">Visible</p>'
    ]


def test_an_unclosed_html_comment_does_not_raise_and_keeps_the_text_before_it():
    html = '<div class="Page"><p class="NarrativeText">Hi</p><!-- unclosed'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert any((e.text or "").startswith("Hi") for e in elements)


@pytest.mark.parametrize(
    ("body", "expected_text"),
    [
        (
            "<table><tr><th><div>Unit</div><div>Price</div></th>"
            "<td><div>10</div><div>20</div></td></tr></table>",
            "Unit Price 10 20",
        ),
        ("<ul><li><div>Name</div><div>Role</div></li></ul>", "Name Role"),
        ("<div>First block.</div><div>Second block.</div>", "First block. Second block."),
        ("<div>First block.</div><p></p><div>Second block.</div>", "First block. Second block."),
        ("<ul><li><div>Name<span></span></div><div>Role</div></li></ul>", "Name Role"),
    ],
)
def test_v2_parser_keeps_the_text_of_adjacent_divs_apart(body: str, expected_text: str):
    html = f'<div class="Page">{body}</div>'

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)

    assert [e.text for e in elements if e.text] == [expected_text]


@pytest.mark.parametrize("skip_headers_and_footers", [True, False])
def test_v2_parser_can_skip_headers_and_footers(skip_headers_and_footers: bool):
    html = (
        '<body class="Document"><div class="Page">'
        "<header><p>Acme Corp intranet</p></header>"
        "<p>The quarterly results are in.</p>"
        "<footer>Page 1 of 3</footer>"
        "</div></body>"
    )

    elements = partition_html(
        text=html,
        html_parser_version="v2",
        skip_headers_and_footers=skip_headers_and_footers,
        unique_element_ids=False,
    )

    texts = [element.text for element in elements if element.text]
    if skip_headers_and_footers:
        assert texts == ["The quarterly results are in."]
        assert not any(element.category in ("Header", "Footer") for element in elements)
    else:
        assert "Acme Corp intranet" in texts
        assert "Page 1 of 3" in texts


@pytest.mark.parametrize(
    ("page_content", "expected_when_skipping"),
    [
        pytest.param(
            '<div id="wrap"><header>SKIP</header><p>Main</p><footer>SKIP</footer></div>',
            "Main",
            id="inside a wrapper that becomes one text element",
        ),
        pytest.param(
            '<header class="Letterhead">SKIP</header><p>Main</p>',
            "Main",
            id="header tag with another ontology class",
        ),
        pytest.param(
            '<footer class="Paragraph">SKIP</footer><p>Main</p>',
            "Main",
            id="footer tag with another ontology class",
        ),
        pytest.param(
            '<p class="Header">Kept</p><p class="Footer">Main</p>',
            "Kept Main",
            id="Header and Footer classes on other tags",
        ),
        pytest.param(
            "<header><p>SKIP</p><footer>SKIP</footer></header>Tail<p>Main</p>",
            "Tail Main",
            id="nested tags and text after a header",
        ),
        pytest.param(
            '<section class="Section"><HEADER>SKIP</HEADER><p>Main</p></section>',
            "Main",
            id="inside a layout element",
        ),
        pytest.param(
            "<table><tr><td><header>SKIP</header>Main</td></tr></table>",
            "Main",
            id="inside a table cell",
        ),
    ],
)
@pytest.mark.parametrize("skip_headers_and_footers", [True, False])
def test_v2_parser_skips_headers_and_footers_by_html_tag(
    page_content: str, expected_when_skipping: str, skip_headers_and_footers: bool
):
    elements = partition_html(
        text=f'<div class="Page">{page_content}</div>',
        html_parser_version="v2",
        skip_headers_and_footers=skip_headers_and_footers,
    )

    words = " ".join(e.text for e in elements).split()
    html = "".join(e.metadata.text_as_html or "" for e in elements)
    assert [w for w in words if w != "SKIP"] == expected_when_skipping.split()
    assert ("SKIP" in words) is (not skip_headers_and_footers and "SKIP" in page_content)
    assert ("SKIP" in html) is ("SKIP" in words)


@pytest.mark.parametrize(
    "html",
    [
        '<header><div class="Page"><p>Content</p></div></header>',
        '<footer><div class="Page"><p>Content</p></div></footer>',
        '<header><body class="Document"><div class="Page"><p>Content</p></div></body></header>',
        '<div><header><div class="Page"><p>Content</p></div></header></div><p>Outside</p>',
    ],
)
def test_v2_parser_returns_no_elements_when_the_only_page_is_in_a_skipped_tag(html: str):
    def partition(skip_headers_and_footers: bool):
        return partition_html(
            text=html,
            html_parser_version="v2",
            skip_headers_and_footers=skip_headers_and_footers,
        )

    assert partition(skip_headers_and_footers=True) == []
    assert "Content" in [e.text for e in partition(skip_headers_and_footers=False)]


def test_v2_parser_keeps_a_page_outside_the_skipped_tag():
    elements = partition_html(
        text=(
            '<header><div class="Page"><p>Skipped</p></div></header>'
            '<div class="Page"><p>Main</p></div>'
        ),
        html_parser_version="v2",
        skip_headers_and_footers=True,
    )

    assert [e.text for e in elements if e.text] == ["Main"]


@pytest.mark.parametrize("skip_headers_and_footers", [True, False])
def test_v2_parser_still_raises_when_the_html_never_had_a_page(skip_headers_and_footers: bool):
    with pytest.raises(ValueError, match="element found in the HTML"):
        partition_html(
            text="<header>Site Header</header><p>Content</p>",
            html_parser_version="v2",
            skip_headers_and_footers=skip_headers_and_footers,
        )


def test_multivalued_html_attributes_are_space_joined_in_text_as_html():
    # language=HTML
    html = """
    <body class="Document">
        <div class="Page" data-page-number="1">
            <a class="Hyperlink" href="https://example.com" rel="noopener noreferrer">docs</a>
            <a
                class="Hyperlink"
                href="https://example.com/ext"
                target="_blank"
                rel="nofollow"
            >ext</a>
            <table class="Table">
                <tr class="TableRow"><th id="c1">Col 1</th><th id="c2">Col 2</th></tr>
                <tr class="TableRow"><td headers="c1 c2">Val</td></tr>
            </table>
        </div>
    </body>
    """

    elements = partition_html(text=html, html_parser_version="v2", unique_element_ids=False)
    html_output = " ".join(e.metadata.text_as_html or "" for e in elements)

    assert 'rel="noopener noreferrer"' in html_output
    assert 'rel="nofollow noopener noreferrer"' in html_output
    assert 'headers="c1 c2"' in html_output
    assert "&#x27;" not in html_output
    assert "['" not in html_output


def test_ontology_element_to_html_joins_list_attributes_and_escapes_values():
    from unstructured.documents.ontology import Hyperlink

    link = Hyperlink(
        text="docs",
        additional_attributes={
            "href": "https://example.com",
            "rel": ['noopener"bad', "noreferrer"],
        },
    )

    assert link.to_html() == (
        '<a class="Hyperlink" href="https://example.com" rel="noopener&quot;bad noreferrer">'
        "docs</a>"
    )
