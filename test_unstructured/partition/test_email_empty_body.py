import io
from email.message import EmailMessage

import pytest

from unstructured.documents.elements import Text
from unstructured.partition.email import (
    EmailPartitioningContext,
    _EmailPartitioner,
    partition_email,
)


@pytest.mark.parametrize("html", ["", " \n ", "<html><body></body></html>"])
def test_empty_preferred_html_does_not_hide_the_plain_body(html):
    message = EmailMessage()
    message["Subject"] = "Body fallback"
    message.set_content("The usable plain text body.")
    message.add_alternative(html, subtype="html")

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()), process_attachments=False, languages=["eng"]
    )

    assert [e.text for e in elements] == ["The usable plain text body."]
    assert elements[0].metadata.subject == "Body fallback"


def test_empty_preferred_plain_text_falls_back_to_html():
    message = EmailMessage()
    message.set_content("")
    message.add_alternative("<p>The usable HTML body.</p>", subtype="html")

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        content_source="text/plain",
        process_attachments=False,
        languages=["eng"],
    )

    assert [e.text for e in elements] == ["The usable HTML body."]


def test_nonempty_preference_is_kept_and_alternatives_are_not_duplicated():
    message = EmailMessage()
    message.set_content("Plain body.")
    message.add_alternative("<p>HTML body.</p>", subtype="html")

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()), process_attachments=False, languages=["eng"]
    )

    assert [e.text for e in elements] == ["HTML body."]


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
@pytest.mark.parametrize("cte", ["8bit", "base64", "quoted-printable"])
def test_fallback_body_recovers_an_unknown_charset(content_source, cte):
    message = EmailMessage()
    if content_source == "text/html":
        message.set_content("Résumé — café", charset="utf-8", cte=cte)
        message.add_alternative("<html><body></body></html>", subtype="html")
        fallback = message.get_payload(0)
    else:
        message.set_content("")
        message.add_alternative("<p>Résumé — café</p>", subtype="html", charset="utf-8", cte=cte)
        fallback = message.get_payload(1)
    fallback.set_param("charset", "unknown-vendor-encoding", replace=True)

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        content_source=content_source,
        process_attachments=False,
        languages=["fra"],
    )

    assert [element.text for element in elements] == ["Résumé — café"]


@pytest.mark.parametrize("content_source", ["text/html", "text/plain"])
def test_an_attachment_is_not_selected_as_the_empty_body_fallback(content_source):
    message = EmailMessage()
    subtype = content_source.split("/")[1]
    message.set_content("", subtype=subtype)
    other_subtype = "plain" if subtype == "html" else "html"
    message.add_attachment("Attachment only", subtype=other_subtype, filename="attached.txt")

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        content_source=content_source,
        process_attachments=False,
        languages=["eng"],
    )

    assert elements == []


def test_body_selection_does_not_consume_the_remaining_elements_before_yielding(monkeypatch):
    message = EmailMessage()
    message.set_content("Preferred body")
    ctx = EmailPartitioningContext(file=io.BytesIO(message.as_bytes()))
    produced = []

    def iter_parts(self, body_part):
        for text in ("First", "Second"):
            produced.append(text)
            yield Text(text)

    monkeypatch.setattr(_EmailPartitioner, "_iter_body_part_elements", iter_parts)
    elements = _EmailPartitioner(ctx)._iter_email_body_elements()

    assert next(elements).text == "First"
    assert produced == ["First"]
    assert [element.text for element in elements] == ["Second"]


@pytest.mark.parametrize("tag", ["header", "footer"])
def test_filtered_empty_html_still_falls_back_to_plain_body(tag):
    """An HTML-only filter does not suppress the plain rendition after empty-body fallback."""
    shared = "This text occurs in the HTML banner and the plain rendition."
    plain = shared + " The plain rendition also contains this sentence."
    message = EmailMessage()
    message.set_content(plain)
    message.add_alternative(
        f"<html><body><{tag}><p>{shared}</p></{tag}></body></html>",
        subtype="html",
    )

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        process_attachments=False,
        languages=["eng"],
        skip_headers_and_footers=True,
    )

    assert [element.text for element in elements] == [plain]


@pytest.mark.parametrize("tag", ["header", "footer"])
def test_filtered_nonempty_html_keeps_the_preferred_rendition(tag):
    """Remaining HTML content prevents fallback and does not restore the filtered banner."""
    message = EmailMessage()
    message.set_content("The plain alternative must remain unselected.")
    message.add_alternative(
        f"<html><body><{tag}><p>Filtered banner text.</p></{tag}>"
        "<p>The visible HTML body remains usable.</p></body></html>",
        subtype="html",
    )

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()),
        process_attachments=False,
        languages=["eng"],
        skip_headers_and_footers=True,
    )

    assert [element.text for element in elements] == ["The visible HTML body remains usable."]
