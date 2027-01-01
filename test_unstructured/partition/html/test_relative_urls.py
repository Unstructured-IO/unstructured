from types import SimpleNamespace

import pytest

from unstructured.partition.html import partition_html


@pytest.mark.parametrize("parser_version", ["v1", "v2"])
def test_opt_in_resolves_links_using_the_document_base(parser_version):
    elements = partition_html(
        text='<head><base href="https://example.com/docs/"></head>'
        '<body class="Document"><div class="Page"><p class="NarrativeText">'
        '<a href="../guide?q=1#section">Guide</a></p></div></body>',
        resolve_relative_urls=True,
        html_parser_version=parser_version,
        languages=["eng"],
    )

    element = next(e for e in elements if e.text == "Guide")
    if parser_version == "v1":
        assert element.metadata.link_urls == ["https://example.com/guide?q=1#section"]
    else:
        assert 'href="https://example.com/guide?q=1#section"' in element.metadata.text_as_html


def test_url_input_resolves_against_the_final_response_url(monkeypatch):
    from unstructured.partition.html import partition as module

    monkeypatch.setattr(
        module,
        "safe_get",
        lambda *args, **kwargs: SimpleNamespace(
            ok=True,
            headers={"Content-Type": "text/html"},
            url="https://example.com/final/article/",
            content=b'<p><a href="../source">Source</a></p>',
        ),
    )

    element = partition_html(
        url="https://example.com/old", resolve_relative_urls=True, languages=["eng"]
    )[0]

    assert element.metadata.link_urls == ["https://example.com/final/source"]


def test_resolution_uses_only_the_first_base_and_keeps_absolute_schemes():
    elements = partition_html(
        text='<head><base href="https://example.com/a/"><base href="https://other.test/"></head>'
        '<body><p><a href="page">Page</a> <a href="mailto:a@example.com">Mail</a></p>'
        '<img src="../image.png" alt="Image"></body>',
        resolve_relative_urls=True,
        languages=["eng"],
    )

    assert elements[0].metadata.link_urls == ["https://example.com/a/page", "mailto:a@example.com"]
    assert elements[1].metadata.image_url == "https://example.com/image.png"


@pytest.mark.parametrize("resolve", [False, True])
def test_without_a_base_url_relative_links_remain_relative(resolve):
    element = partition_html(
        text='<p><a href="source">Source</a></p>',
        resolve_relative_urls=resolve,
        languages=["eng"],
    )[0]
    assert element.metadata.link_urls == ["source"]


def test_existing_default_keeps_relative_link_values():
    element = partition_html(
        text='<base href="https://example.com/"><p><a href="source">Source</a></p>',
        languages=["eng"],
    )[0]
    assert element.metadata.link_urls == ["source"]


def test_bad_reference_does_not_prevent_resolution_of_other_links():
    html = (
        '<?xml version="1.0" encoding="UTF-8"?><html><head><base href="https://example.com/">'
        '</head><body><p><a href="http://[foo">Bad</a> <a href="good">Good</a></p></body></html>'
    )
    element = partition_html(text=html, resolve_relative_urls=True, languages=["eng"])[0]
    assert element.metadata.link_urls == ["http://[foo", "https://example.com/good"]


def test_invalid_base_leaves_relative_link_intact():
    html = '<base href="http://[foo"><p><a href="source">Source</a></p>'
    element = partition_html(text=html, resolve_relative_urls=True, languages=["eng"])[0]
    assert element.metadata.link_urls == ["source"]


def test_resolution_honors_the_configured_parse_depth(monkeypatch):
    monkeypatch.setenv("UNSTRUCTURED_HTML_HUGE_TREE", "1")
    html = '<base href="https://example.com/">' + "<div>" * 300
    html += '<p><a href="source">Source</a></p>' + "</div>" * 300
    element = partition_html(text=html, resolve_relative_urls=True, languages=["eng"])[0]
    assert element.metadata.link_urls == ["https://example.com/source"]


def test_control_character_does_not_abort_url_resolution():
    html = (
        '<base href="https://example.com/"><p><a href="a&#12;b">Bad</a> '
        '<a href=" good ">Good</a></p>'
    )
    elements = partition_html(text=html, resolve_relative_urls=True, languages=["eng"])
    assert elements[0].metadata.link_urls[-1] == "https://example.com/good"


def test_v2_keeps_nested_table_in_the_original_paragraph():
    html = (
        '<base href="https://example.com/"><div class="Page">'
        '<p class="NarrativeText">Totals follow.<table><tr><td>1</td></tr></table>'
        "End of note.</p></div>"
    )

    def extract(resolve):
        return [
            (e.category, e.text)
            for e in partition_html(
                text=html,
                resolve_relative_urls=resolve,
                html_parser_version="v2",
                languages=["eng"],
            )
        ]

    assert extract(True) == extract(False)


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        (" https://example.com/path/ ", "https://example.com/path/page"),
        ("https://example.com:99999/", "page"),
        ("https://example.com/" + "a" * 8192, "page"),
        ("https://example.com/" + "a" * 2048, "page"),
    ],
)
def test_base_limits_and_port_validation(base, expected):
    element = partition_html(
        text=f'<base href="{base}"><p><a href="page">Link</a></p>',
        resolve_relative_urls=True,
        languages=["eng"],
    )[0]
    assert element.metadata.link_urls == [expected]


def test_data_images_do_not_enter_urljoin(monkeypatch):
    from unstructured.partition.html import partition as module

    original = module.urljoin
    data = "data:image/png;base64," + "A" * 16384

    def checked_join(base, value):
        assert value != data
        return original(base, value)

    monkeypatch.setattr(module, "urljoin", checked_join)
    partition_html(
        text=f'<base href="https://example.com/"><img src="{data}" alt="Image">',
        resolve_relative_urls=True,
        languages=["eng"],
    )


@pytest.mark.parametrize("route", ["auto", "md"])
def test_downloaded_links_use_final_url(route, monkeypatch):
    from unstructured.partition import auto, md

    if route == "auto":
        module, partitioner = auto, auto.partition
        content_type, body = "text/html", b'<p><a href="report.pdf">Report</a></p>'
    else:
        module, partitioner = md, md.partition_md
        content_type, body = "text/markdown", b"[Report](report.pdf)"
    response = SimpleNamespace(
        ok=True,
        url="https://example.com/final/article/",
        encoding="utf-8",
        headers={"Content-Type": content_type + "; charset=utf-8"},
        content=body,
        text=body.decode("utf-8"),
    )
    monkeypatch.setattr(module, "safe_get", lambda *args, **kwargs: response)
    elements = partitioner(
        url="https://example.com/old", resolve_relative_urls=True, languages=["eng"]
    )
    assert elements[0].metadata.link_urls == ["https://example.com/final/article/report.pdf"]


def test_email_download_does_not_supply_a_base_for_html_attachments(monkeypatch):
    from unstructured.partition import auto

    response = SimpleNamespace(
        ok=True,
        url="https://archive.example.com/mail/123.eml",
        encoding=None,
        headers={"Content-Type": "message/rfc822"},
        content=b"From: test@example.com\nSubject: Report\n\nSee attached.",
    )
    monkeypatch.setattr(auto, "safe_get", lambda *args, **kwargs: response)
    monkeypatch.setattr(auto, "detect_filetype", lambda **kwargs: auto.FileType.EML)

    def email(**kwargs):
        assert "_document_url" not in kwargs
        return partition_html(
            text='<p><a href="report.pdf">Report</a></p>',
            resolve_relative_urls=kwargs["resolve_relative_urls"],
            languages=["eng"],
        )

    monkeypatch.setattr(auto._PartitionerLoader, "get", lambda self, file_type: email)
    elements = auto.partition(url=response.url, resolve_relative_urls=True, languages=["eng"])
    assert elements[0].metadata.link_urls == ["report.pdf"]


def test_url_growth_is_bounded_across_references():
    from unstructured.partition.html.partition import HtmlPartitionerOptions

    opts = HtmlPartitionerOptions(
        file_path=None,
        file=None,
        text="<p>Test</p>",
        encoding=None,
        url=None,
        headers={},
        ssl_verify=True,
        skip_headers_and_footers=False,
        detection_origin=None,
        resolve_relative_urls=True,
    )
    base = "https://example.com/"
    opts._remaining_url_growth = len(base)
    assert opts.resolve_reference(base, "one") == base + "one"
    assert opts.resolve_reference(base, "two") == "two"


def test_resolution_does_not_enable_huge_tree(monkeypatch):
    monkeypatch.delenv("UNSTRUCTURED_HTML_HUGE_TREE", raising=False)
    html = '<base href="https://example.com/"><p><a href="first">First</a></p>'
    html += "<div>" * 300 + "<p>Too deep</p>" + "</div>" * 300
    elements = partition_html(text=html, resolve_relative_urls=True, languages=["eng"])
    assert elements[0].metadata.link_urls == ["https://example.com/first"]
    assert all("Too deep" not in e.text for e in elements)


def test_v2_resolves_links_alongside_control_characters_and_data_images():
    html = (
        '<head><base href="https://example.com/"></head>'
        '<body class="Document"><div class="Page"><p class="NarrativeText">'
        '<a href="a&#12;b">Bad</a> <a href="good">Good</a>'
        '<img src="data:image/png;base64,AAAA" alt="Example"></p></div></body>'
    )
    elements = partition_html(
        text=html, resolve_relative_urls=True, html_parser_version="v2", languages=["eng"]
    )
    assert any("https://example.com/good" in (e.metadata.text_as_html or "") for e in elements)
