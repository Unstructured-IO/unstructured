# pyright: reportPrivateUsage=false

"""Test suite for `unstructured.partition.email` module."""

from __future__ import annotations

import base64
import codecs
import email.policy
import io
import os
import pathlib
import tempfile
import tracemalloc
from email.message import EmailMessage
from typing import IO, Any

import pytest

from test_unstructured.unit_utils import (
    FixtureRequest,
    LogCaptureFixture,
    Mock,
    assert_round_trips_through_JSON,
    example_doc_path,
    function_mock,
)
from unstructured.chunking.title import chunk_by_title
from unstructured.cleaners.core import group_broken_paragraphs
from unstructured.documents.elements import (
    CompositeElement,
    DataSourceMetadata,
    Element,
    ElementMetadata,
    ListItem,
    NarrativeText,
    Table,
    TableChunk,
    Text,
    Title,
)
from unstructured.file_utils.model import FileType
from unstructured.partition.auto import _PartitionerLoader, partition
from unstructured.partition.email import (
    EmailPartitioningContext,
    _AttachmentPartitioner,  # pyright: ignore[reportPrivateUsage]
    _unwrap_flowed_text,  # pyright: ignore[reportPrivateUsage]
    partition_email,
)
from unstructured.staging.base import elements_to_json
from unstructured.utils import dependency_exists

EXPECTED_OUTPUT = [
    NarrativeText(text="This is a test email to use for unit tests."),
    Text(text="Important points:"),
    ListItem(text="Roses are red"),
    ListItem(text="Violets are blue"),
]


def test_partition_email_from_filename_can_partition_an_RFC_822_email():
    assert partition_email(example_doc_path("eml/simple-rfc-822.eml")) == [
        NarrativeText("This is an RFC 822 email message."),
        NarrativeText(
            "An RFC 822 message is characterized by its simple, text-based format, which includes"
            ' a header and a body. The header contains structured fields such as "From", "To",'
            ' "Date", and "Subject", each followed by a colon and the corresponding information.'
            " The body follows the header, separated by a blank line, and contains the main"
            " content of the email."
        ),
        NarrativeText(
            "The structure ensures compatibility and readability across different email systems"
            " and clients, adhering to the standards set by the Internet Engineering Task Force"
            " (IETF)."
        ),
    ]


def test_partition_email_from_file_can_partition_an_email():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        assert partition_email(file=f) == EXPECTED_OUTPUT


def test_partition_email_from_spooled_temp_file_can_partition_an_email():
    with tempfile.SpooledTemporaryFile() as file:
        with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
            file.write(f.read())
        file.seek(0)

        assert partition_email(file=file) == EXPECTED_OUTPUT


@pytest.mark.parametrize("buffering", [0, -1])
def test_partition_email_reads_a_file_like_object_that_cannot_seek(buffering):
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    reader_fd, writer_fd = os.pipe()
    with os.fdopen(writer_fd, "wb") as writer:
        writer.write(eml_bytes)
    with os.fdopen(reader_fd, "rb", buffering=buffering) as reader:
        assert not reader.seekable()
        elements = partition_email(file=reader)
        assert reader.read() == b""
        assert not reader.closed

    assert elements == expected


@pytest.mark.parametrize("buffering", [0, -1])
def test_partition_email_does_not_parse_a_nonblocking_pipe_prefix(buffering):
    reader_fd, writer_fd = os.pipe()
    with (
        os.fdopen(reader_fd, "rb", buffering=buffering) as reader,
        os.fdopen(writer_fd, "wb") as writer,
    ):
        os.set_blocking(reader_fd, False)
        writer.write(b"Subject: test\nContent-Type: text/plain\n\nPartial body.")
        writer.flush()
        with pytest.raises(ValueError, match="would block"):
            partition_email(file=reader)
        assert not reader.closed


def test_partition_email_rewinds_io_base_with_inherited_seekable():
    class RewindableAdapter(io.IOBase):
        def __init__(self, data):
            self.stream = io.BytesIO(data)

        def read(self, size=-1):
            return self.stream.read(size)

        def seek(self, offset, whence=0):
            return self.stream.seek(offset, whence)

    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()
    expected = partition_email(file=io.BytesIO(eml_bytes))
    stream = RewindableAdapter(eml_bytes)
    assert not stream.seekable()
    stream.read(350)
    assert partition_email(file=stream) == expected


def test_partition_email_propagates_unrelated_seek_error():
    class BrokenSeek(io.BytesIO):
        def seek(self, offset, whence=0):
            raise OSError("seek failed")

    with pytest.raises(OSError, match="seek failed"):
        partition_email(file=BrokenSeek(b"Subject: test\n\nMessage"))


def test_partition_email_still_rewinds_a_seekable_file():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    stream = io.BytesIO(eml_bytes)
    stream.read(7)  # -- like a caller that peeked at the first bytes before partitioning --
    elements = partition_email(file=stream)

    assert elements == expected


class _StreamWithoutSeekableQuery:
    """Readable, rewindable adapter without the optional seekable() query."""

    def __init__(self, stream):
        self.stream = stream

    def read(self, *args):
        return self.stream.read(*args)

    def seek(self, *args):
        return self.stream.seek(*args)


def test_partition_email_still_rewinds_a_stream_without_a_seekable_query():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = f.read()

    expected = partition_email(file=io.BytesIO(eml_bytes))

    stream = io.BytesIO(eml_bytes)
    stream.read(7)
    elements = partition_email(file=_StreamWithoutSeekableQuery(stream))

    assert elements == expected
    assert stream.tell() == len(eml_bytes)


@pytest.mark.parametrize("from_file", [False, True])
def test_partition_email_reads_an_email_that_starts_with_a_UTF_8_BOM(
    tmp_path: pathlib.Path, from_file: bool
):
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        eml_bytes = codecs.BOM_UTF8 + f.read()
    file_path = tmp_path / "with-bom.eml"
    file_path.write_bytes(eml_bytes)

    elements = (
        partition_email(file=io.BytesIO(eml_bytes))
        if from_file
        else partition_email(str(file_path))
    )

    assert elements == EXPECTED_OUTPUT
    assert all(e.metadata.subject == "Test Email" for e in elements)
    assert all(
        e.metadata.sent_to == ["NotMatthew <NotMatthew@notunstructured.com>"] for e in elements
    )


def test_partition_email_can_partition_an_HTML_only_email_with_Base64_ISO_8859_1_charset():
    assert partition_email(example_doc_path("eml/mime-html-only.eml")) == [
        NarrativeText("This is a text/html part."),
        NarrativeText(
            "The first emoticon, :) , was proposed by Scott Fahlman in 1982 to indicate just or"
            " sarcasm in text emails."
        ),
        NarrativeText(
            "Gmail was launched by Google in 2004 with 1 GB of free storage, significantly more"
            " than what other services offered at the time."
        ),
    ]


def test_extract_email_from_text_plain_matches_elements_extracted_from_text_html():
    file_path = example_doc_path("eml/fake-email.eml")

    elements_from_text = partition_email(file_path, content_source="text/plain")
    elements_from_html = partition_email(file_path, content_source="text/html")

    assert all(e.text == eo.text for e, eo in zip(elements_from_text, EXPECTED_OUTPUT))
    assert elements_from_html == EXPECTED_OUTPUT
    assert all(eh.text == et.text for eh, et in zip(elements_from_html, elements_from_text))


def test_partition_email_round_trips_via_json():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert_round_trips_through_JSON(elements)


# -- transfer-encodings --------------------------------------------------------------------------


def test_partition_email_partitions_an_HTML_part_with_Base64_encoded_UTF_8_charset():
    assert partition_email(example_doc_path("eml/fake-email-b64.eml")) == EXPECTED_OUTPUT


def test_partition_email_partitions_a_text_plain_part_with_Base64_encoded_windows_1255_charset():
    elements = partition_email(
        example_doc_path("eml/email-no-utf8-2008-07-16.062410.eml"),
        content_source="text/plain",
    )

    assert len(elements) == 30
    assert elements[1].text.startswith("אני חושב שזה לא יהיה מקצועי והוגן שאני אראה לך היכן")


@pytest.mark.parametrize("charset", ["ks_c_5601-1987", "euc-kr"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_partition_email_reads_cp949_hangul_in_a_part_labelled_as_euc_kr(
    charset: str, subtype: str
):
    # -- "똠" and "뷁" are in code page 949 but not in KS X 1001, the strict EUC-KR set --
    text = "똠방각하 뷁 회의 안내"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode("cp949"), maintype="text", subtype=subtype, cte="base64")
    msg.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert elements[0].text == text


def test_partition_email_keeps_reading_valid_euc_kr_as_euc_kr():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("회의 안내".encode("euc_kr"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "euc-kr")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "회의 안내"


def test_partition_email_composes_a_euc_kr_makeup_sequence():
    # -- Python's EUC-KR codec writes "똠" as a KS X 1001 makeup sequence; code page 949 would
    # -- read those bytes as separate jamo, so strict EUC-KR must come first --
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("똠 회의".encode("euc_kr"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "euc-kr")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "똠 회의"


def test_partition_email_replaces_only_the_undecodable_bytes_of_a_damaged_euc_kr_part():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    payload = "똠방각하 ".encode("cp949") + b"\xff" + " 회의 안내".encode("cp949")
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "ks_c_5601-1987")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "똠방각하 \ufffd 회의 안내"


def test_partition_email_reads_cp949_hangul_in_a_text_attachment_labelled_as_euc_kr():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "똠방각하 뷁 회의 안내".encode("cp949"),
        maintype="text",
        subtype="plain",
        filename="notes.txt",
    )
    attachment = next(msg.iter_attachments())
    attachment.set_param("charset", "ks_c_5601-1987")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["똠방각하 뷁 회의 안내"]


@pytest.mark.parametrize("charset", ["gb2312", "euc-cn"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("cte", ["base64", "quoted-printable"])
def test_partition_email_reads_gbk_text_in_a_part_labelled_as_gb2312(
    charset: str, subtype: str, cte: str
):
    # -- "镕" is in GBK (code page 936) but not in GB 2312 --
    text = "朱镕基总理访问东京"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode("gbk"), maintype="text", subtype=subtype, cte=cte)
    msg.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert elements[0].text == text


# -- strict GB 2312 must come first: GBK would read "・" and "―" as "·" and "—", and the bytes of
# -- "通知" are valid UTF-8 too --
@pytest.mark.parametrize("text", ["北京・上海―东京", "通知"])
def test_partition_email_keeps_reading_valid_gb2312_as_gb2312(text: str):
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(text.encode("gb2312"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "gb2312")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == text


def test_partition_email_replaces_only_the_undecodable_bytes_of_a_damaged_gb2312_part():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    # -- the second byte of "第" is missing in both places. GB 18030, a larger superset, would read
    # -- the two bytes left and the digits after them as one character --
    damaged = "第".encode("gbk")[:1]
    payload = "朱镕基 ".encode("gbk") + damaged + b"1" + damaged + b"2" + "章".encode("gbk")
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "gb2312")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "朱镕基 \ufffd1\ufffd2章"


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_partition_email_reads_UTF_8_text_in_a_part_labelled_as_gb2312(bom: bytes):
    # -- GBK would read the last byte of "中" and the "a" after it as one character --
    text = "版本中abc"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(bom + text.encode("utf-8"), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "gb2312")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == text


def test_partition_email_reads_gbk_text_in_a_text_attachment_labelled_as_gb2312():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "朱镕基总理访问东京".encode("gbk"),
        maintype="text",
        subtype="plain",
        filename="notes.txt",
    )
    attachment = next(msg.iter_attachments())
    attachment.set_param("charset", "gb2312")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["朱镕基总理访问东京"]


@pytest.mark.parametrize("charset", ["iso-8859-1", "latin1"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("cte", ["8bit", "base64", "quoted-printable"])
def test_partition_email_reads_windows_1252_text_in_a_part_labelled_as_iso_8859_1(
    charset: str, subtype: str, cte: str
):
    text = "Coste: 50 € “hola” – fin"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode("cp1252"), maintype="text", subtype=subtype, cte=cte)
    msg.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert elements[0].text == text


@pytest.mark.parametrize(
    ("charset", "payload", "expected_value"),
    [
        ("iso-8859-1", b"Un caf\xe9 con le\xf1a", "Un café con leña"),
        # -- 0xB3 is "ł" in ISO-8859-2 and "³" in Windows-1252 --
        ("iso-8859-2", b"Sto z\xb3oty \x80", "Sto złoty \x80"),
    ],
)
def test_partition_email_keeps_reading_other_text_in_its_declared_charset(
    charset: str, payload: bytes, expected_value: str
):
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", charset)

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == expected_value


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        # -- curly quotes, dashes, "€" and "™" show that the text is UTF-8 --
        ("it’s a café, 50 €", "utf-8"),
        ("“Łódź” – Москва", "utf-8"),
        ("ESPAÑA™", "utf-8"),
        # -- and so does a BOM --
        ("Ł", "utf-8-sig"),
        # -- and so does a byte that Windows-1252 does not define --
        ("MÁLAGA", "utf-8"),
        ("čaj", "utf-8"),
        ("MÁLAGA, ESPAÑA", "utf-8"),
        # -- these Windows-1252 bytes are also valid UTF-8, for other text --
        ("JOSÉ’S", "cp1252"),
        ("CAFÉ…", "cp1252"),
        ("café…”", "cp1252"),
        ("IRMÃ”", "cp1252"),
        ("50 Â€", "cp1252"),
        ("Â€Â€", "cp1252"),
        ("Â€É’", "cp1252"),
        ("NESTLÉ\xa0 JOSÉ’S", "cp1252"),
    ],
)
def test_partition_email_tells_UTF_8_from_windows_1252_in_a_part_labelled_as_iso_8859_1(
    text: str, encoding: str
):
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(text.encode(encoding), maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "iso-8859-1")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == text


@pytest.mark.parametrize(
    ("payload", "expected_value"),
    [
        # -- the undefined byte stays a control character, and the rest is read as Windows-1252 --
        *(
            (b"Coste: 50 \x80 " + bytes([b]), f"Coste: 50 € {chr(b)}")
            for b in b"\x81\x8d\x8f\x90\x9d"
        ),
        # -- a curly quote in UTF-8, pasted into Windows-1252 text --
        (b"caf\xe9 50 \x80 \xe2\x80\x9d", "café 50 € â€\x9d"),
        # -- the same without an undefined byte --
        (b"caf\xe9 50 \x80 \xe2\x80\x99", "café 50 € â€™"),
    ],
)
def test_partition_email_reads_windows_1252_text_that_is_not_valid_UTF_8(
    payload: bytes, expected_value: str
):
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "iso-8859-1")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == expected_value


@pytest.mark.parametrize("text", ["ESPAÑA", "Straße", "NESTLɠ JOSɒS"])
def test_partition_email_does_not_detect_UTF_8_without_punctuation_labelled_as_iso_8859_1(
    text: str,
):
    """A known limit: the same bytes can be Windows-1252 text, such as "NESTLÉ" and "JOSÉ’S"."""
    payload = text.encode("utf-8")
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(payload, maintype="text", subtype="plain", cte="base64")
    msg.set_param("charset", "iso-8859-1")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert elements[0].text == payload.decode("cp1252")


def test_partition_email_reads_windows_1252_text_in_a_text_attachment_labelled_as_iso_8859_1():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "Coste: 50 €".encode("cp1252"), maintype="text", subtype="plain", filename="notes.txt"
    )
    next(msg.iter_attachments()).set_param("charset", "iso-8859-1")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["Coste: 50 €"]


def _encoded_word(text: str, charset: str, encoding: str) -> str:
    """`text` written in `encoding`, as an RFC 2047 encoded-word labelled `charset`."""
    return f"=?{charset}?B?{base64.b64encode(text.encode(encoding)).decode()}?="


# -- text that has characters its label lacks, with the encoding it is really written in --
_MISLABELLED_HEADER_TEXTS = [
    ("euc-kr", "cp949", "네일샾 예약"),
    ("ks_c_5601-1987", "cp949", "네일샾 예약"),
    ("euc-kr", "utf-8", "네일샾 예약"),
    ("gb2312", "gbk", "朱镕基先生"),
    # -- the bytes of "請" are the Armenian letter "Ո" in UTF-8 --
    ("gb2312", "gbk", "請查收"),
    ("gb2312", "utf-8", "版本中abc"),
    ("iso-8859-1", "cp1252", "Price – “€5”"),
    ("iso-8859-1", "utf-8", "It’s a café"),
    # -- a UTF-8 BOM shows the encoding whatever the label is, and is not part of the text --
    ("iso-8859-1", "utf-8-sig", "café"),
    ("windows-1252", "utf-8-sig", "café"),
    ("shift_jis", "utf-8-sig", "日本語"),
    ("utf-8", "utf-8-sig", "café"),
]


@pytest.mark.parametrize(("charset", "encoding", "text"), _MISLABELLED_HEADER_TEXTS)
@pytest.mark.parametrize("from_file_path", [True, False])
def test_partition_email_reads_an_encoded_header_in_the_encoding_it_is_really_written_in(
    tmp_path: pathlib.Path, charset: str, encoding: str, text: str, from_file_path: bool
):
    word = _encoded_word(text, charset, encoding)
    eml = (
        f"From: {word} <from@example.com>\r\n"
        f"To: {word} <to@example.com>\r\n"
        f"Cc: {word} <cc@example.com>\r\n"
        f"Bcc: {word} <bcc@example.com>\r\n"
        f"Subject: Re: {word}\r\n"
        "\r\n"
        "Hello.\r\n"
    ).encode("ascii")
    if from_file_path:
        file_path = tmp_path / "message.eml"
        file_path.write_bytes(eml)
        elements = partition_email(str(file_path))
    else:
        elements = partition_email(file=io.BytesIO(eml))

    metadata = elements[0].metadata
    assert metadata.subject == f"Re: {text}"
    assert metadata.sent_from == [f"{text} <from@example.com>"]
    assert metadata.sent_to == [f"{text} <to@example.com>"]
    assert metadata.cc_recipient == [f"{text} <cc@example.com>"]
    assert metadata.bcc_recipient == [f"{text} <bcc@example.com>"]


@pytest.mark.parametrize(("charset", "encoding", "text"), _MISLABELLED_HEADER_TEXTS)
def test_partition_email_reads_an_encoded_attachment_name_in_the_encoding_it_is_really_written_in(
    charset: str, encoding: str, text: str
):
    word = _encoded_word(f"{text}.txt", charset, encoding)
    eml = (
        "From: from@example.com\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: multipart/mixed; boundary=B\r\n"
        "\r\n"
        "--B\r\n"
        "\r\n"
        "See the attached notes.\r\n"
        "--B\r\n"
        "Content-Type: text/plain\r\n"
        f'Content-Disposition: attachment; filename="{word}"\r\n'
        "\r\n"
        "Room 7\r\n"
        "--B--\r\n"
    ).encode("ascii")

    elements = partition_email(file=io.BytesIO(eml), process_attachments=True)

    assert [(e.text, e.metadata.filename) for e in elements] == [
        ("See the attached notes.", None),
        ("Room 7", f"{text}.txt"),
    ]


@pytest.mark.parametrize(
    ("damaged_byte", "expected_value"),
    [
        (b"", "네일샾 예약 안내 " * 4 + "끝"),
        (b"\x8c", "네일\ufffd\ufffd 예약 안내 " * 4 + "끝\ufffd"),
    ],
)
def test_partition_email_reads_the_long_encoded_subject_of_an_attached_email(
    damaged_byte: bytes, expected_value: str
):
    # -- by default, Python folds a header this long again when the attached email is serialized,
    # -- and cannot do so when the header has a character that it could not decode --
    subject = ("네일샾 예약 안내 " * 4 + "끝").encode("cp949") + damaged_byte
    eml = (
        "From: from@example.com\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: multipart/mixed; boundary=B\r\n"
        "\r\n"
        "--B\r\n"
        "\r\n"
        "See the attached email.\r\n"
        "--B\r\n"
        "Content-Type: message/rfc822\r\n"
        "Content-Disposition: attachment\r\n"
        "\r\n"
        f"Subject: =?euc-kr?B?{base64.b64encode(subject).decode()}?=\r\n"
        "\r\n"
        "Room 7\r\n"
        "--B--\r\n"
    ).encode("ascii")

    elements = partition_email(file=io.BytesIO(eml), process_attachments=True)

    assert [e.text for e in elements] == ["See the attached email.", "Room 7"]
    assert elements[1].metadata.subject == expected_value


@pytest.mark.parametrize(
    ("header", "field_name", "expected_value"),
    [
        # -- encoded-words next to a byte that is not ASCII and not encoded --
        (b"Subject: =?gb2312?Q?=A8=43?= \xff", "subject", "– \ufffd"),
        (
            b"To: =?gb2312?Q?=A8=43?= \xff <to@example.com>",
            "sent_to",
            ["– \ufffd <to@example.com>"],
        ),
        # -- a name with an encoded line break, which Python does not allow in an address --
        (
            b"From: "
            + _encoded_word("김\r\n철수", "utf-8", "utf-8").encode()
            + b" <kim@example.com>",
            "sent_from",
            ["김 철수 <kim@example.com>"],
        ),
        (
            b"From: " + _encoded_word("샾\n", "euc-kr", "cp949").encode() + b" <shop@example.com>",
            "sent_from",
            ["샾 <shop@example.com>"],
        ),
        # -- the same, where the line break is only read once the BOM has shown the encoding --
        (
            b"From: "
            + _encoded_word("김\n철수", "utf-16", "utf-8-sig").encode()
            + b" <kim@example.com>",
            "sent_from",
            ["김 철수 <kim@example.com>"],
        ),
    ],
)
@pytest.mark.parametrize("content_type", ["message/rfc822", "multipart/signed"])
def test_partition_email_reads_an_attached_email_with_a_malformed_header(
    header: bytes, field_name: str, expected_value: str | list[str], content_type: str
):
    if content_type == "message/rfc822":
        attachment = b"\r\n" + header + b"\r\n\r\nRoom 7\r\n"
    else:
        attachment = header + b"\r\n\r\n--C\r\n\r\nRoom 7\r\n--C--\r\n"
    eml = (
        b"From: from@example.com\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=B\r\n"
        b"\r\n"
        b"--B\r\n"
        b"\r\n"
        b"See the attached email.\r\n"
        b"--B\r\n"
        b"Content-Type: " + content_type.encode() + b"; boundary=C\r\n"
        b"Content-Disposition: attachment; filename=forward.eml\r\n" + attachment + b"--B--\r\n"
    )

    elements = partition_email(file=io.BytesIO(eml), process_attachments=True)

    assert [e.text for e in elements] == ["See the attached email.", "Room 7"]
    assert getattr(elements[1].metadata, field_name) == expected_value


@pytest.mark.parametrize(
    ("subject", "expected_value"),
    [
        # -- a KS X 1001 makeup sequence, which code page 949 reads as separate jamo --
        (_encoded_word("똠", "euc-kr", "euc_kr"), "똠"),
        # -- GBK reads "・" and "―" as "·" and "—", and the bytes of "通知" are valid UTF-8 too --
        (_encoded_word("北京・上海―东京", "gb2312", "gb2312"), "北京・上海―东京"),
        (_encoded_word("通知", "gb2312", "gb2312"), "通知"),
        (_encoded_word("Café", "iso-8859-1", "latin-1"), "Café"),
        (_encoded_word("“Łódź”", "utf-8", "utf-8"), "“Łódź”"),
        # -- Python reads bytes that EUC-KR lacks as UTF-8; code page 949 reads these as "횋" --
        (_encoded_word("CAFÉ", "euc-kr", "utf-8"), "CAFÉ"),
        # -- so it also reads a word that has text in both encodings --
        ("=?euc-kr?Q?=C7=D1=B1=DB_CAF=C3=89?=", "한글 CAFÉ"),
        ("=?ks_c_5601-1987?Q?CAF=C3=89_=C7=D1=B1=DB?=", "CAFÉ 한글"),
        ("=?gb2312?Q?=BB=E1=D2=E9_CAF=C3=89?=", "会议 CAFÉ"),
        ("=?gb2312?Q?=BB=E1=D2=E9_5=E2=82=AC?=", "会议 5€"),
        # -- all the bytes of this one are valid UTF-8 --
        ("=?gb2312?Q?=CD=A8=D6=AA_CAF=C3=89?=", "通知 CAFÉ"),
        # -- and an "É" or "€" whose bytes are in different words or partly not encoded --
        ("=?euc-kr?Q?CAF=C3?= =?euc-kr?Q?=89S?=", "CAFÉS"),
        ("=?euc-kr?Q?CAF=C3?=\r\n =?euc-kr?Q?=89S?=", "CAFÉS"),
        ("=?gb2312?Q?CAF=C3?= =?gb2312?Q?=89S?=", "CAFÉS"),
        ("=?us-ascii?Q?CAF=C3?= =?euc-kr?Q?=89S?=", "CAFÉS"),
        ("=?x-unknown?Q?CAF=C3?= =?euc-kr?Q?=89S?=", "CAFÉS"),
        ("=?euc-kr?Q?5=E2?= =?euc-kr?Q?=82?= =?euc-kr?Q?=ACS?=", "5€S"),
        ("CAF\udcc3=?euc-kr?Q?=89S?=", "CAFÉS"),
        # -- no charset can read all of these --
        ("=?euc-kr?Q?=8C?=", "\ufffd"),
        ("=?iso-8859-1?Q?=81=93?=", "\x81\x93"),
        # -- a UTF-8 BOM before bytes that are not UTF-8, and a BOM alone --
        ("=?iso-8859-1?Q?=EF=BB=BFcaf=E9?=", "ï»¿café"),
        ("=?utf-8?Q?=EF=BB=BF?=", "\ufeff"),
        # -- not valid encoded-words --
        ("=?euc-kr?B?j?=", "j"),
        ("=?euc-kr\0?Q?=8Cc?=", "=?euc-kr\0?Q?=8Cc?="),
        ("=??Q?a?=", "a"),
    ],
)
def test_partition_email_leaves_other_encoded_headers_unchanged(subject: str, expected_value: str):
    eml = f"Subject: {subject}\r\n\r\nHello.\r\n".encode("ascii", "surrogateescape")

    assert partition_email(file=io.BytesIO(eml))[0].metadata.subject == expected_value


def test_partition_email_leaves_names_with_text_in_two_encodings_unchanged():
    word = "=?euc-kr?Q?=C7=D1=B1=DB_CAF=C3=89?="
    eml = (
        f"From: {word} <from@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: multipart/mixed; boundary=B\r\n"
        "\r\n"
        "--B\r\n"
        "\r\n"
        "See the attached file.\r\n"
        "--B\r\n"
        "Content-Type: text/plain\r\n"
        f'Content-Disposition: attachment; filename="{word}.txt"\r\n'
        "\r\n"
        "Room 7\r\n"
        "--B--\r\n"
    ).encode("ascii")

    elements = partition_email(file=io.BytesIO(eml), process_attachments=True)

    assert elements[0].metadata.sent_from == ["한글 CAFÉ <from@example.com>"]
    assert elements[-1].metadata.filename == "한글 CAFÉ.txt"


def test_partition_email_reads_a_long_mislabelled_header_split_into_several_words():
    texts = ["네일샾 예약 ", "똠방각하 ", "펲시"]
    words = "\r\n ".join(_encoded_word(text, "euc-kr", "cp949") for text in texts)
    eml = f"Subject: {words}\r\n\r\nHello.\r\n".encode("ascii")

    assert partition_email(file=io.BytesIO(eml))[0].metadata.subject == "네일샾 예약 똠방각하 펲시"


def test_partition_email_reads_a_character_split_between_two_words_of_an_attachment_name():
    eml = (
        b"From: from@example.com\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=B\r\n"
        b"\r\n"
        b"--B\r\n"
        b"Content-Type: text/plain\r\n"
        b'Content-Disposition: attachment; filename="=?euc-kr?Q?CAF=C3?= =?euc-kr?Q?=89S.txt?="\r\n'
        b"\r\n"
        b"Room 7\r\n"
        b"--B--\r\n"
    )

    elements = partition_email(file=io.BytesIO(eml), process_attachments=True)

    assert elements[-1].metadata.filename == "CAFÉS.txt"


@pytest.mark.parametrize(
    "text",
    [
        "=?gb2312?Q?=A8=43?=",
        "a.=?euc-kr?B?j2M=?=",
        "=?iso-8859-1?q?=80?=b",
        # -- decoded, these are half of a surrogate pair, which cannot be encoded again --
        "=?unicode-escape?Q?=5Cud800?=",
        "=?utf-7?Q?+2AA-?=",
    ],
)
def test_partition_email_leaves_a_message_id_that_looks_like_an_encoded_word_unchanged(text: str):
    eml = (
        f"Message-ID: <{text}@example.com>\r\nSubject: =?gb2312?Q?=A8=43?=\r\n\r\nHello.\r\n"
    ).encode("ascii")

    metadata = partition_email(file=io.BytesIO(eml))[0].metadata

    assert metadata.email_message_id == f"{text}@example.com"
    assert metadata.subject == "–"


@pytest.mark.parametrize(
    "text",
    ["a=?gb2312?Q?=A8=43?=b", "a=?unicode-escape?Q?=5Cud800?=b", "a=?utf-7?Q?+2AA-?=b"],
)
def test_partition_email_leaves_other_text_that_looks_like_an_encoded_word_unchanged(text: str):
    # -- Python does not decode an encoded-word that touches other text in a boundary or a name --
    eml = (
        f"From: {text} <from@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        f'Content-Type: multipart/mixed; boundary="{text}"\r\n'
        "\r\n"
        f"--{text}\r\n"
        "\r\n"
        "Hello.\r\n"
        f"--{text}--\r\n"
    ).encode("ascii")

    elements = partition_email(file=io.BytesIO(eml))

    assert [e.text for e in elements] == ["Hello."]
    assert elements[0].metadata.sent_from == [f"{text} <from@example.com>"]


@pytest.mark.parametrize("text", ["=?unicode-escape?Q?=5Cud800?=", "=?utf-7?Q?+2AA-?="])
def test_partition_email_ignores_an_encoded_word_in_a_header_comment(text: str):
    eml = (
        "MIME-Version: 1.0\r\n"
        f"Content-Type: multipart/mixed ({text}); boundary=B\r\n"
        "\r\n"
        "--B\r\n"
        "\r\n"
        "Hello.\r\n"
        "--B--\r\n"
    ).encode("ascii")

    assert [e.text for e in partition_email(file=io.BytesIO(eml))] == ["Hello."]


def test_partition_email_ignores_the_charset_label_of_an_attachment_that_is_not_text():
    # -- the label holds a NUL character, for which `codecs.lookup()` raises ValueError --
    raw = (
        b"Subject: Meeting\n"
        b"MIME-Version: 1.0\n"
        b"Content-Type: multipart/mixed; boundary=XX\n\n"
        b"--XX\n"
        b"Content-Type: text/plain\n\n"
        b"See the attached notes.\n"
        b"--XX\n"
        b"Content-Type: application/octet-stream; charset*=us-ascii''a%00b\n"
        b'Content-Disposition: attachment; filename="notes.txt"\n\n'
        b"The meeting is on Monday.\n"
        b"--XX--\n"
    )

    elements = partition_email(file=io.BytesIO(raw), process_attachments=True)

    assert [e.text for e in elements] == ["See the attached notes.", "The meeting is on Monday."]


@pytest.mark.parametrize("charset", [None, "us-ascii"])
def test_partition_email_reads_a_UTF_8_attachment_that_does_not_declare_its_charset(
    charset: str | None,
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached notes.")
    msg.add_attachment(
        "Réunion à Orléans avec Zoë".encode(),
        maintype="text",
        subtype="plain",
        filename="notes.txt",
    )
    if charset:
        next(msg.iter_attachments()).set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == "notes.txt"]
    assert attached == ["Réunion à Orléans avec Zoë"]


@pytest.mark.parametrize("cte", ["base64", "8bit"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
def test_partition_email_reads_a_UTF_8_body_that_does_not_declare_its_charset(
    subtype: str, cte: str
):
    text = "Réunion à Orléans avec Zoë"
    body = text if subtype == "plain" else f"<html><body><p>{text}</p></body></html>"
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content(body.encode(), maintype="text", subtype=subtype, cte=cte)

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == text


def test_partition_email_does_not_guess_the_encoding_of_undeclared_text_that_is_not_UTF_8():
    msg = EmailMessage()
    msg["Subject"] = "Meeting"
    msg.set_content("Café at noon".encode("cp1252"), maintype="text", subtype="plain", cte="base64")

    assert partition_email(file=io.BytesIO(msg.as_bytes()))[0].text == "Caf\ufffd at noon"


@pytest.mark.parametrize("charset", [None, "us-ascii"])
@pytest.mark.parametrize(
    ("subtype", "filename", "content", "expected_value"),
    [
        pytest.param(
            "csv",
            "members.csv",
            "이름,부서\n홍길동,개인정보보호팀\n김철수,정보보안팀\n".encode("cp949"),
            "이름 부서\n\n홍길동 개인정보보호팀\n\n김철수 정보보안팀",
            marks=pytest.mark.skipif(
                not dependency_exists("pandas"), reason="requires the csv extra"
            ),
        ),
        (
            "plain",
            "notes.txt",
            "個人情報の取り扱いについてご案内します。".encode("shift_jis"),
            "個人情報の取り扱いについてご案内します。",
        ),
        (
            "html",
            "notice.html",
            '<html><meta charset="euc-kr"><p>개인정보 처리방침</p></html>'.encode("euc_kr"),
            "개인정보 처리방침",
        ),
    ],
)
def test_partition_email_passes_on_the_bytes_of_a_text_attachment_that_does_not_declare_its_charset(
    subtype: str, filename: str, content: bytes, expected_value: str, charset: str | None
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached file.")
    msg.add_attachment(content, maintype="text", subtype=subtype, filename=filename)
    if charset:
        next(msg.iter_attachments()).set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == filename]
    assert attached == [expected_value]


@pytest.mark.parametrize(
    ("subtype", "filename", "content", "encoding", "expected_value"),
    [
        # -- not in the encoding the caller specified --
        ("plain", "notes.txt", "Room 7: 회의실".encode("cp949"), "utf-8", "Room 7: "),
        ("plain", "notes.txt", "Room 7: 회의실".encode("cp949"), "ascii", "Room 7: "),
        # -- not in any encoding that can be detected --
        ("plain", "notes.txt", b"Room 7: " + bytes(range(128, 256)) * 3, None, "Room 7: "),
        # -- not valid in the document format: XML that declares no encoding is UTF-8 --
        (
            "xml",
            "notes.xml",
            '<?xml version="1.0"?><a>Room 7: 회의실</a>'.encode("cp949"),
            None,
            "Room 7: ",
        ),
        # -- not recognized as text by libmagic, and no filename ("l" is a byte of "人") --
        ("plain", None, "個人情報の取り扱いについてご案内します。".encode("shift_jis"), None, "l"),
    ],
)
def test_partition_email_keeps_the_ASCII_text_of_an_attachment_it_cannot_partition_from_its_bytes(
    subtype: str, filename: str | None, content: bytes, encoding: str | None, expected_value: str
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached files.")
    msg.add_attachment(content, maintype="text", subtype=subtype, filename=filename)
    msg.add_attachment("The other attachment.", filename="other.txt")

    elements = partition_email(
        file=io.BytesIO(msg.as_bytes()), process_attachments=True, encoding=encoding
    )

    texts = [e.text for e in elements]
    assert len(texts) == 3
    assert texts[0] == "See the attached files."
    assert expected_value in texts[1]
    assert "\ufffd" in texts[1]
    assert texts[2] == "The other attachment."


@pytest.mark.parametrize("charset", [None, "us-ascii"])
@pytest.mark.parametrize(
    ("subtype", "filename", "text", "expected_value"),
    [
        # -- detected as Big5, which reads the symbol and the letter after it as one character --
        (
            "plain",
            "notes.txt",
            "Temperature was 21°C today.",
            "Temperature was 21\ufffdC today.",
        ),
        (
            "plain",
            "notes.txt",
            "Please don’t reply to this message.",
            "Please don\ufffdt reply to this message.",
        ),
        ("plain", "notes.txt", "Set to 20°C or 25°C", "Set to 20\ufffdC or 25\ufffdC"),
        # -- detected as cp437, in which the byte is another character --
        ("plain", "notes.txt", "Price: 40€ per seat", "Price: 40\ufffd per seat"),
        # -- HTML and XML that declare no encoding --
        (
            "html",
            "notes.html",
            "<p>Temperature was 21°C today.</p>",
            "Temperature was 21\ufffdC today.",
        ),
        (
            "xml",
            "notes.xml",
            "<a>Temperature was 21°C today.</a>",
            "Temperature was 21\ufffdC today.",
        ),
        # -- HTML that declares an encoding it is not in, or one that does not exist --
        (
            "html",
            "notes.html",
            '<html><meta charset="utf-8"><p>Price: 40€ per seat</p></html>',
            "Price: 40\ufffd per seat",
        ),
        (
            "html",
            "notes.html",
            '<html><meta charset="unknown"><p>Price: 40€ per seat</p></html>',
            "Price: 40\ufffd per seat",
        ),
        # -- HTML with its declaration too far into the document to be used for detection --
        (
            "html",
            "notes.html",
            f'<html><!--{"-" * 8192}--><meta charset="windows-1252"><p>It was 21°C.</p></html>',
            "It was 21\ufffdC.",
        ),
        # -- a symbol that is repeated is no more evidence of the encoding than a single one --
        pytest.param(
            "csv",
            "rooms.csv",
            "Room,Temp\n" + "Server room,21°C\n" * 20,
            "Room Temp" + "\n\nServer room 21\ufffdC" * 20,
            id="repeated-symbol",
            marks=pytest.mark.skipif(
                not dependency_exists("pandas"), reason="requires the csv extra"
            ),
        ),
    ],
)
def test_partition_email_does_not_guess_the_encoding_of_an_attachment_with_few_non_ASCII_bytes(
    subtype: str, filename: str, text: str, expected_value: str, charset: str | None
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached file.")
    msg.add_attachment(text.encode("cp1252"), maintype="text", subtype=subtype, filename=filename)
    if charset:
        next(msg.iter_attachments()).set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    attached = [e.text for e in elements if e.metadata.filename == filename]
    if subtype == "xml":
        # -- with libmagic, XML that has no declaration is read as plain text, tags included --
        assert len(attached) == 1
        assert "21\ufffdC today" in attached[0]
    else:
        assert attached == [expected_value]


@pytest.mark.parametrize(
    ("subtype", "filename", "content", "encoding"),
    [
        ("plain", "notes.txt", "It was 21°C today.".encode("cp1252"), "cp1252"),
        (
            "plain",
            "notes.txt",
            codecs.BOM_UTF16_LE + "It was 21°C today.".encode("utf-16-le"),
            None,
        ),
        (
            "html",
            "notes.html",
            '<html><meta charset="windows-1252"><p>It was 21°C today.</p></html>'.encode("cp1252"),
            None,
        ),
        (
            "html",
            "notes.html",
            (
                '<html><meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
                "<p>It was 21°C today.</p></html>"
            ).encode("cp1252"),
            None,
        ),
        (
            "xml",
            "notes.xml",
            '<?xml version="1.0" encoding="windows-1252"?><a>It was 21°C today.</a>'.encode(
                "cp1252"
            ),
            None,
        ),
    ],
)
def test_partition_email_reads_an_attachment_with_few_non_ASCII_bytes_when_its_encoding_is_known(
    subtype: str, filename: str, content: bytes, encoding: str | None
):
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached file.")
    msg.add_attachment(content, maintype="text", subtype=subtype, filename=filename)

    elements = partition_email(
        file=io.BytesIO(msg.as_bytes()), process_attachments=True, encoding=encoding
    )

    attached = [e.text for e in elements if e.metadata.filename == filename]
    assert attached == ["It was 21°C today."]


@pytest.mark.parametrize("charset", [None, "us-ascii"])
@pytest.mark.parametrize(
    ("head", "text", "encoding", "expected"),
    [
        (
            '<script charset="utf-8" src="x.js"></script><meta charset="windows-1252">',
            "Price: 40€ per seat",
            None,
            "Price: 40€ per seat",
        ),
        (
            '<script>const charset = "big5";</script><meta charset="windows-1252">',
            "Temperature was 21°C today.",
            None,
            "Temperature was 21°C today.",
        ),
        ('<meta charset=\n"windows-1252">', "Set to 20°C or 25°C", None, "Set to 20°C or 25°C"),
        ('<meta charset="iso-8859-1">', "It was 21°C today.", None, "It was 21°C today."),
        # -- as in browsers, ISO-8859-1 is read as Windows-1252 --
        ('<meta charset="iso-8859-1">', "Please don’t reply.", None, "Please don’t reply."),
        ('<meta charset="latin1">', "Wait…then pay 40€", None, "Wait…then pay 40€"),
        # -- a declaration inside a comment does not count --
        ('<!--<meta charset="big5">-->', "It was 21°C today.", None, "It was 21\ufffdC today."),
        # -- the caller's encoding takes precedence over the document's --
        ('<meta charset="iso-8859-1">', "Price: 40€ per seat", "cp1252", "Price: 40€ per seat"),
        # -- these ASCII tags cannot be in UTF-16 or UTF-32, even if decoding succeeds --
        ('<meta charset="utf-16">', "Set to 20°C or 25°C", None, "Set to 20\ufffdC or 25\ufffdC"),
        (
            '<meta charset="UTF_32_LE">',
            "Set to 20°C or 25°C",
            None,
            "Set to 20\ufffdC or 25\ufffdC",
        ),
    ],
)
def test_partition_email_uses_the_declared_encoding_of_an_HTML_attachment(
    head: str, text: str, encoding: str | None, expected: str, charset: str | None
):
    msg = EmailMessage()
    msg.set_content("See the attached file.")
    content = f"<html>{head}<p>{text}</p></html>".encode("cp1252")
    msg.add_attachment(content, maintype="text", subtype="html", filename="notes.html")
    if charset:
        next(msg.iter_attachments()).set_param("charset", charset)

    elements = partition_email(
        file=io.BytesIO(msg.as_bytes()), process_attachments=True, encoding=encoding
    )

    assert [e.text for e in elements if e.metadata.filename == "notes.html"] == [expected]


@pytest.mark.parametrize(
    ("subtype", "content", "expected"),
    [
        # -- 0x81 is not defined in Windows-1252, so this can only be ISO-8859-1 --
        (
            "html",
            b'<html><meta charset="iso-8859-1"><p>It was 21\xb0C\x81 today.</p></html>',
            "It was 21°C\x81 today.",
        ),
        # -- "똠" is in cp949 but not in EUC-KR --
        (
            "html",
            '<html><meta charset="euc-kr"><p>Room 7: 똠</p></html>'.encode("cp949"),
            "Room 7: 똠",
        ),
        # -- "€" is a control character in ISO-8859-9 and ISO-8859-11 --
        (
            "html",
            '<html><meta charset="iso-8859-9"><p>Işık: 5 €</p></html>'.encode("cp1254"),
            "Işık: 5 €",
        ),
        (
            "html",
            '<html><meta charset="iso-8859-11"><p>ราคา: 5 €</p></html>'.encode("cp874"),
            "ราคา: 5 €",
        ),
        # -- XML is read in exactly the encoding it declares: 0x92 is a control character here --
        (
            "xml",
            b'<?xml version="1.0" encoding="iso-8859-1"?><a>Room\x927 is 21\xb0C</a>',
            "Room\x927 is 21°C",
        ),
    ],
)
def test_partition_email_reads_a_declared_encoding_as_its_superset_only_in_HTML_and_when_valid(
    subtype: str, content: bytes, expected: str
):
    msg = EmailMessage()
    msg.set_content("See the attached file.")
    msg.add_attachment(content, maintype="text", subtype=subtype, filename=f"notes.{subtype}")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    assert [e.text for e in elements if e.metadata.filename == f"notes.{subtype}"] == [expected]


def test_partition_email_does_not_retry_an_attachment_after_a_memory_error(
    monkeypatch: pytest.MonkeyPatch,
):
    msg = EmailMessage()
    msg.set_content("See the attached file.")
    content = "個人情報の取り扱いについてご案内します。".encode("shift_jis")
    msg.add_attachment(content, maintype="text", subtype="plain", filename="notes.txt")
    calls: list[Any] = []

    def raise_memory_error(**kwargs: Any):
        calls.append(kwargs)
        raise MemoryError

    monkeypatch.setattr("unstructured.partition.auto.partition", raise_memory_error)

    with pytest.raises(MemoryError):
        partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)
    assert len(calls) == 1


def test_partition_email_partitions_an_html_part_with_quoted_printable_encoded_ISO_8859_1_charset():
    elements = partition_email(
        example_doc_path("eml/email-no-utf8-2014-03-17.111517.eml"),
        content_source="text/html",
        process_attachments=False,
    )

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    # "Google Accounts" is the alt text of the logo in the first table cell
    assert elements[0].text.startswith(
        "Google Accounts Slava Gxyzxyz Hi Slava, The password for your Google"
    )


# -- edge-cases ----------------------------------------------------------------------------------


def test_partition_email_does_not_split_hyphenated_values_in_the_body():
    """`.eml` bodies are dense with short `Field: value` lines, the worst case for the bug.

    Each of these lines used to become one element per hyphen-delimited fragment, so a regex
    or PII pass downstream could never match the value.
    """
    assert [e.text for e in partition_email(example_doc_path("eml/hyphenated-values.eml"))] == [
        "Customer: Acme Corp",
        "Phone: 555-123-4567",
        "SSN: 456-78-9012",
        "Effective: 2026-08-19",
        "Card: 4111-1111-1111-1111",
        "Contact: Jean-Luc Picard",
        "Service: my-service-prod",
        "Thanks",
    ]


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
def test_partition_email_keeps_a_symbol_inside_a_short_line_of_the_body(sep: str):
    """Plain-text bodies delegate to `partition_text`, so they get the same grouping."""
    message = (
        "MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\n"
        "Torque\n\n10 N\u00b7m\n\nSELECT * FROM users\n\nBye now.\n"
    )
    file = io.BytesIO(message.replace("\n", sep).encode("utf-8"))

    assert [e.text for e in partition_email(file=file)] == [
        "Torque",
        "10 N\u00b7m",
        "SELECT * FROM users",
        "Bye now.",
    ]


def test_partition_email_accepts_a_whitespace_only_file():
    """Should produce no elements but should not raise an exception."""
    assert partition_email(example_doc_path("eml/empty.eml")) == []


def test_partition_email_can_partition_an_empty_email():
    assert (
        partition_email(example_doc_path("eml/mime-no-body.eml"), process_attachments=False) == []
    )


def test_partition_email_falls_back_to_plain_text_when_the_html_part_is_only_a_comment():
    msg = EmailMessage()
    msg["Subject"] = "Hi"
    msg["From"] = "a@example.com"
    msg["To"] = "b@example.com"
    msg.set_content("Hello there, the plain-text body is fine.")
    msg.add_alternative("<!-- tracking pixel removed -->", subtype="html")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()))

    assert [e.text for e in elements] == ["Hello there, the plain-text body is fine."]


def test_partition_email_does_not_break_on_an_encrypted_message():
    assert (
        partition_email(example_doc_path("eml/fake-encrypted.eml"), process_attachments=False) == []
    )


def test_partition_email_finds_content_when_it_is_marked_with_content_disposition_inline():
    elements = partition_email(
        example_doc_path("eml/email-inline-content-disposition.eml"), process_attachments=False
    )

    assert len(elements) == 1
    e = elements[0]
    assert isinstance(e, Text)
    assert e.text == "This is a test of inline"


def test_partition_email_from_filename_malformed_encoding():
    elements = partition_email(filename=example_doc_path("eml/fake-email-malformed-encoding.eml"))
    assert elements == EXPECTED_OUTPUT


# -- format=flowed (RFC 3676) ----------------------------------------------------------------------


def _flowed_email(body: str, params: str = "format=flowed") -> io.BytesIO:
    content_type = f"text/plain; charset=utf-8; {params}"
    return io.BytesIO(f"MIME-Version: 1.0\r\nContent-Type: {content_type}\r\n\r\n{body}".encode())


def test_partition_email_joins_the_wrapped_lines_of_flowed_text():
    file = _flowed_email("Hi Sam, \r\nthe room moved \r\nto B12.\r\n\r\nSee you there.\r\n")

    assert [e.text for e in partition_email(file=file)] == [
        "Hi Sam, the room moved to B12.",
        "See you there.",
    ]


def test_partition_email_keeps_a_url_wrapped_in_flowed_text_whole():
    """With `delsp=yes`, as Apple Mail sends, the space before each wrap is not part of the text."""
    file = _flowed_email(
        "Get it from https://example.com/reports/2026/ \r\nq4-summary.pdf before the call.\r\n",
        params="delsp=yes; format=flowed",
    )

    assert [e.text for e in partition_email(file=file)] == [
        "Get it from https://example.com/reports/2026/q4-summary.pdf before the call."
    ]


def test_partition_email_keeps_a_list_after_a_wrapped_paragraph_as_separate_elements():
    wrapped = "".join(f"This is line {i} of a long update \r\n" for i in range(15))
    file = _flowed_email(
        f"{wrapped}about the project.\r\n\r\n"
        "Action items:\r\n- Book the room for Friday\r\n- Send the agenda to Sam\r\n"
    )

    elements = partition_email(file=file)

    assert [e.text for e in elements[1:]] == [
        "Action items:",
        "Book the room for Friday",
        "Send the agenda to Sam",
    ]
    assert [e.category for e in elements[2:]] == ["ListItem", "ListItem"]


_FLOWED_SHORT_LINES = (
    "Report is here: \r\nhttps://example.com/x now\r\n"
    "Phone: 555-1234\r\nRoom: B12\r\n\r\nThanks\r\n"
)


def test_partition_email_keeps_short_lines_after_a_wrapped_line_separate():
    elements = partition_email(file=_flowed_email(_FLOWED_SHORT_LINES))

    assert [e.text for e in elements] == [
        "Report is here: https://example.com/x now",
        "Phone: 555-1234",
        "Room: B12",
        "Thanks",
    ]


def test_partition_email_drops_the_empty_quoted_lines_of_flowed_text():
    file = _flowed_email(
        "Works for me.\r\n\r\n> Hi all,\r\n>\r\n"
        "> Can we meet \r\n> on Friday?\r\n> \r\n>> Sure\r\n>>\r\n"
    )

    assert [e.text for e in partition_email(file=file)] == [
        "Works for me.",
        "> Hi all,",
        "> Can we meet on Friday?",
        ">> Sure",
    ]


def test_partition_email_reads_a_paragraph_grouper_of_None_as_not_set_for_flowed_text():
    elements = partition_email(file=_flowed_email(_FLOWED_SHORT_LINES), paragraph_grouper=None)

    assert [e.text for e in elements] == [
        "Report is here: https://example.com/x now",
        "Phone: 555-1234",
        "Room: B12",
        "Thanks",
    ]


def test_partition_email_uses_the_paragraph_grouper_of_the_caller_for_flowed_text():
    elements = partition_email(
        file=_flowed_email(_FLOWED_SHORT_LINES), paragraph_grouper=group_broken_paragraphs
    )

    assert [e.text for e in elements] == [
        "Report is here: https://example.com/x now Phone: 555-1234 Room: B12",
        "Thanks",
    ]


def test_partition_email_does_not_join_lines_of_text_that_is_not_flowed():
    file = _flowed_email("Room \r\nB12 \r\n", params="format=fixed")

    assert [e.text for e in partition_email(file=file)] == ["Room", "B12"]


@pytest.mark.parametrize(
    ("text", "expected_value"),
    [
        # -- quoted lines are joined within a quote depth, not across depths --
        ("> one \n> two\n>> three \n> four", "> one two\n>> three \n> four"),
        # -- a signature separator ends in a space but isn't wrapped --
        ("Bye \n-- \nAnn \nLee", "Bye \n-- \nAnn Lee"),
        # -- a blank line ends the paragraph --
        ("one \n\ntwo", "one \n\ntwo"),
        # -- as does a quoted line with no text, whose ">" is dropped --
        ("> one \n>\n> two", "> one \n\n> two"),
        # -- as does a line of only spaces --
        ("one \n   \ntwo", "one \n\ntwo"),
        # -- the extra space before a line starting with "From " or ">" is removed --
        (" From here \non", "From here on"),
        (" >5 items \nleft", ">5 items left"),
        ("one \r\ntwo\r\nthree", "one two\nthree"),
    ],
)
def test_unwrap_flowed_text(text: str, expected_value: str):
    assert _unwrap_flowed_text(text, delete_space=False) == expected_value


# -- error behaviors -----------------------------------------------------------------------------


def test_partition_email_raises_when_no_message_source_is_specified():
    with pytest.raises(ValueError, match="no document specified; either a `filename` or `file`"):
        partition_email()


def test_partition_email_raises_with_invalid_content_type():
    with pytest.raises(ValueError, match="'application/json' is not a valid value for content_s"):
        partition_email(example_doc_path("eml/fake-email.eml"), content_source="application/json")


# -- .metadata -----------------------------------------------------------------------------------


def test_partition_email_augments_message_body_elements_with_email_metadata():
    elements = partition_email(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))

    assert all(
        e.metadata.bcc_recipient == ["John <john@example.com>", "Mary <mary@example.com>"]
        for e in elements
    )
    assert all(
        e.metadata.cc_recipient == ["Tom <tom@example.com>", "Alice <alice@example.com>"]
        for e in elements
    )
    assert all(e.metadata.email_message_id == "2143658709@example.com" for e in elements)
    assert all(e.metadata.sent_from == ["sender@example.com"] for e in elements)
    assert all(
        e.metadata.sent_to == ["Bob <bob@example.com>", "Sue <sue@example.com>"] for e in elements
    )
    assert all(e.metadata.subject == "Example Plain-Text MIME Message" for e in elements)


def test_partition_email_keeps_non_ascii_display_names_readable():
    # -- mail clients write a non-ASCII display name as an RFC 2047 encoded-word, which
    # -- `email.utils.formataddr()` would produce again, e.g. "=?utf-8?b?5byg5Lyf?=" for "张伟" --
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = "José García <jose@ejemplo.es>"
    msg["To"] = "张伟 <zhang@example.cn>, Jürgen Müller <juergen@beispiel.de>"
    msg["Cc"] = '"Müller, Jürgen" <j.mueller@beispiel.de>'
    msg["Bcc"] = "Zoë <zoe@example.com>"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["José García <jose@ejemplo.es>"]
    assert element.metadata.sent_to == [
        "张伟 <zhang@example.cn>",
        "Jürgen Müller <juergen@beispiel.de>",
    ]
    assert element.metadata.cc_recipient == ['"Müller, Jürgen" <j.mueller@beispiel.de>']
    assert element.metadata.bcc_recipient == ["Zoë <zoe@example.com>"]


def test_partition_email_accepts_non_ascii_addresses():
    # -- RFC 6532 allows UTF-8 in addresses; `email.utils.formataddr()` raises on them --
    msg = EmailMessage(policy=email.policy.SMTPUTF8)
    msg["From"] = "José <josé@ejemplo.es>"
    msg["To"] = "Jürgen <jürgen@beispiel.de>, alice@example.com"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["José <josé@ejemplo.es>"]
    assert element.metadata.sent_to == ["Jürgen <jürgen@beispiel.de>", "alice@example.com"]


def test_partition_email_drops_the_empty_entry_of_an_address_group():
    # -- RFC 5322 group syntax: "undisclosed-recipients:;" names a group with no members --
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "undisclosed-recipients:;"
    msg["Cc"] = "Team: bob@example.com, carol@example.com;"
    msg["Bcc"] = "undisclosed-recipients:;"
    msg.set_content("Hello")

    element = partition_email(file=io.BytesIO(msg.as_bytes()))[0]

    assert element.metadata.sent_from == ["alice@example.com"]
    assert element.metadata.sent_to is None
    assert element.metadata.cc_recipient == ["bob@example.com", "carol@example.com"]
    assert element.metadata.bcc_recipient is None


# -- .metadata.filename --------------------------------------------------------------------------


def test_partition_email_from_filename_gets_filename_metadata_from_file_path():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))

    assert all(e.metadata.filename == "fake-email.eml" for e in elements)
    assert all(e.metadata.file_directory == example_doc_path("eml") for e in elements)


def test_partition_email_from_file_gets_filename_metadata_None():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f)

    assert all(e.metadata.filename is None for e in elements)
    assert all(e.metadata.file_directory is None for e in elements)


def test_partition_email_from_filename_prefers_metadata_filename():
    elements = partition_email(
        example_doc_path("eml/fake-email.eml"), metadata_filename="a/b/c.eml"
    )

    assert all(e.metadata.filename == "c.eml" for e in elements)
    assert all(e.metadata.file_directory == "a/b" for e in elements)


def test_partition_email_from_file_prefers_metadata_filename():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f, metadata_filename="d/e/f.eml")

    assert all(e.metadata.filename == "f.eml" for e in elements)
    assert all(e.metadata.file_directory == "d/e" for e in elements)


# -- .metadata.filetype --------------------------------------------------------------------------


def test_partition_email_gets_the_EML_MIME_type_in_metadata_filetype_for_message_body_elements():
    EML_MIME_TYPE = "message/rfc822"
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.filetype == EML_MIME_TYPE for e in elements), (
        f"Expected all elements to have '{EML_MIME_TYPE}' as their filetype, but got:"
        f" {repr(elements[0].metadata.filetype)}"
    )


# -- .metadata.languages -------------------------------------------------------------------------


def test_partition_email_element_metadata_has_languages():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.languages == ["eng"] for e in elements)


def test_partition_email_does_not_detect_languages_of_attachments_when_detection_is_disabled():
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("The report you asked for is attached to this message.")
    msg.add_attachment("This is the full text of the annual report.", filename="report.txt")

    elements = partition_email(
        file=io.BytesIO(msg.as_bytes()), languages=[""], process_attachments=True
    )

    assert "This is the full text of the annual report." in [e.text for e in elements]
    assert all(e.metadata.languages is None for e in elements)


def test_partition_email_respects_languages_arg():
    elements = partition_email(example_doc_path("eml/fake-email.eml"), languages=["deu"])
    assert all(element.metadata.languages == ["deu"] for element in elements)


def test_partition_eml_respects_detect_language_per_element():
    elements = partition_email(
        example_doc_path("language-docs/eng_spa_mult.eml"),
        detect_language_per_element=True,
    )
    # languages other than English and Spanish are detected by this partitioner,
    # so this test is slightly different from the other partition tests
    langs = {e.metadata.languages[0] for e in elements if e.metadata.languages is not None}

    assert "eng" in langs
    assert "spa" in langs


# -- .metadata.last_modified ---------------------------------------------------------------------


def test_partition_email_from_file_path_gets_last_modified_from_Date_header():
    elements = partition_email(example_doc_path("eml/fake-email.eml"))
    assert all(e.metadata.last_modified == "2022-12-16T22:04:16+00:00" for e in elements)


def test_partition_email_from_file_gets_last_modified_from_Date_header():
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f)

    assert all(e.metadata.last_modified == "2022-12-16T22:04:16+00:00" for e in elements)


def test_partition_email_from_file_path_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"

    elements = partition_email(
        example_doc_path("eml/fake-email.eml"), metadata_last_modified=metadata_last_modified
    )

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


def test_partition_email_from_file_prefers_metadata_last_modified():
    metadata_last_modified = "2020-07-05T09:24:28"
    with open(example_doc_path("eml/fake-email.eml"), "rb") as f:
        elements = partition_email(file=f, metadata_last_modified=metadata_last_modified)

    assert all(e.metadata.last_modified == metadata_last_modified for e in elements)


# -- chunking ------------------------------------------------------------------------------------


def test_partition_email_chunks_when_so_instructed():
    """Note it's actually the delegate partitioners that do the chunking."""
    elements = partition_email(example_doc_path("eml/fake-email.txt"))
    chunks = partition_email(example_doc_path("eml/fake-email.txt"), chunking_strategy="by_title")
    separately_chunked_chunks = chunk_by_title(elements)

    assert all(isinstance(c, (CompositeElement, Table, TableChunk)) for c in chunks)
    assert chunks != elements
    assert chunks == separately_chunked_chunks


def test_partition_email_chunks_attachments_too():
    chunks = partition_email(
        example_doc_path("eml/fake-email-attachment.eml"),
        chunking_strategy="by_title",
        process_attachments=True,
    )

    assert len(chunks) == 2
    assert all(isinstance(c, CompositeElement) for c in chunks)
    attachment_chunk = chunks[-1]
    assert attachment_chunk.text == "Hey this is a fake attachment!"
    assert attachment_chunk.metadata.filename == "fake-attachment.txt"
    assert attachment_chunk.metadata.attached_to_filename == "fake-email-attachment.eml"
    assert all(c.metadata.last_modified == "2022-12-23T18:08:48+00:00" for c in chunks)


# -- attachments ---------------------------------------------------------------------------------


def test_partition_email_also_partitions_attachments_when_so_instructed():
    elements = partition_email(
        example_doc_path("eml/email-equals-attachment-filename.eml"), process_attachments=True
    )

    assert elements == [
        NarrativeText("Below is an example of an odd filename"),
        Title("Odd filename"),
    ]


@pytest.mark.parametrize("data_source_metadata", [None, DataSourceMetadata(version="2")])
@pytest.mark.parametrize("is_nested", [False, True])
def test_partition_email_does_not_take_url_or_data_source_from_an_attachment(
    data_source_metadata: DataSourceMetadata | None, is_nested: bool
):
    element = NarrativeText(
        "The quick brown fox jumps over the lazy dog.",
        metadata=ElementMetadata(
            data_source=DataSourceMetadata(permissions_data=[{"read": ["everyone"]}]),
            url="https://example.com/report.pdf",
        ),
    )
    msg = EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("See the attached elements.")
    msg.add_attachment(
        elements_to_json([element]).encode(),
        maintype="application",
        subtype="json",
        filename="elements.json",
    )
    if is_nested:
        outer_msg = EmailMessage()
        outer_msg["Subject"] = "Fwd: Report"
        outer_msg.set_content("Forwarding this.")
        outer_msg.add_attachment(msg)
        msg = outer_msg

    elements = partition_email(
        file=io.BytesIO(msg.as_bytes()),
        data_source_metadata=data_source_metadata,
        process_attachments=True,
    )

    attached = [e for e in elements if e.metadata.filename == "elements.json"]
    assert [e.text for e in attached] == [element.text]
    assert attached[0].metadata.url is None
    assert attached[0].metadata.data_source == data_source_metadata


def test_partition_email_can_process_attachments():
    elements = partition_email(
        example_doc_path("eml/fake-email-attachment.eml"), process_attachments=True
    )

    assert elements == [
        Text("Hello!"),
        NarrativeText("Here's the attachments!"),
        NarrativeText("It includes:"),
        ListItem("Lots of whitespace"),
        ListItem("Little to no content"),
        ListItem("and is a quick read"),
        Text("Best,"),
        Text("Mallori"),
        NarrativeText("Hey this is a fake attachment!"),
    ]
    assert all(e.metadata.last_modified == "2022-12-23T18:08:48+00:00" for e in elements)
    attachment_element = elements[-1]
    assert attachment_element.text == "Hey this is a fake attachment!"
    assert attachment_element.metadata.filename == "fake-attachment.txt"
    assert attachment_element.metadata.attached_to_filename == "fake-email-attachment.eml"


def test_partition_email_silently_skips_attachments_it_cannot_partition():
    """Attachments that raise EXPECTED_ATTACHMENT_ERRORS (e.g. ImportError) are skipped."""
    from unittest.mock import patch

    with patch("unstructured.partition.auto.partition") as mock_partition:
        mock_partition.side_effect = ImportError("No module named 'whisper'")
        elements = partition_email(
            example_doc_path("eml/mime-attach-mp3.eml"), process_attachments=True
        )

    # -- No exception; attachment skipped (ImportError is in EXPECTED_ATTACHMENT_ERRORS). --
    assert elements == [
        # -- the email body is partitioned --
        NarrativeText("This is an email with an MP3 attachment."),
        # -- no elements appear for the attachment --
    ]


def test_partition_email_leaves_out_the_signature_of_a_signed_email():
    msg = EmailMessage()
    msg["Subject"] = "Invoice"
    msg.set_content("Please pay the attached invoice by Friday.")
    # -- the start of an S/MIME signature, which is binary, and then more bytes --
    signature = bytes.fromhex("308205e906092a864886f70d010702a08205da") + bytes(range(256))
    msg.add_attachment(
        signature, maintype="application", subtype="pkcs7-signature", filename="smime.p7s"
    )
    msg.set_type("multipart/signed")
    msg.set_param("protocol", "application/pkcs7-signature")

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    assert elements == [NarrativeText("Please pay the attached invoice by Friday.")]


def test_partition_email_does_not_raise_on_multipart_attachment():
    """A multipart/* "attachment" (e.g. a PGP/MIME-signed forwarded message) must not crash.

    `email.contentmanager` has no `get_content()` handler for any `multipart/*` content-type, so
    without special-casing this in `_AttachmentPartitioner._file_bytes`, resolving such an
    attachment's bytes raises `KeyError` -- crashing the whole `partition_email()` call instead
    of gracefully processing or skipping just that one attachment. Regression test for #3922.

    The fixture's attachment is itself a genuine boundary-bearing `multipart/signed` MIME part
    (a PGP-signed forwarded message), so this also guards a second, subtler bug: serializing
    that part verbatim (with its own `Content-Disposition: attachment` header intact) and
    re-parsing it as a new root message made `EmailMessage.get_body()` skip it entirely, i.e.
    the attachment partitioned to zero elements instead of surfacing its signed body text.
    """
    elements = partition_email(
        example_doc_path("eml/mime-attach-multipart-signed.eml"), process_attachments=True
    )

    # -- No exception; the outer email body is partitioned ... --
    assert elements[0] == NarrativeText("This is the main email body.")
    # -- ... and the signed attachment's own body is also partitioned, not silently dropped. --
    assert elements[1] == NarrativeText("This is the signed forwarded message body.")
    assert elements[1].metadata.filename == "signed-message.eml"
    assert elements[1].metadata.attached_to_filename == "mime-attach-multipart-signed.eml"


@pytest.mark.parametrize("subtype", ["global", "rfc822"])
@pytest.mark.parametrize("filename", [None, "forward.eml"])
@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("linesep", [b"\n", b"\r\n"])
def test_partition_email_decodes_base64_message_attachment(subtype, filename, forwarded, linesep):
    """Decode the enclosing part before reading the inner message and its own encoding."""
    inner = EmailMessage()
    inner["MIME-Version"] = "1.0"
    inner["Subject"] = "Café"
    inner.set_content("Invoice attached.", cte="base64")
    outer = EmailMessage()
    outer.set_content("See below.")
    outer.add_attachment(
        inner.as_bytes(policy=email.policy.SMTPUTF8),
        maintype="message",
        subtype=subtype,
        filename=filename,
        cte="base64",
    )

    if forwarded:
        envelope = EmailMessage()
        envelope.add_attachment(outer)
        outer = envelope

    data = outer.as_bytes().replace(b"\n", linesep)
    elements = partition_email(file=io.BytesIO(data))

    assert [e.text for e in elements] == ["See below.", "Invoice attached."]
    assert elements[1].metadata.subject == "Café"
    assert elements[1].metadata.filename == filename


def test_fragmented_base64_message_has_bounded_decode_memory():
    """Whitespace between Base64 characters should not allocate a list of fragments."""
    payload = b"Y W\tJ\vj\f\r\n" * 100_000
    headers = b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    ctx = EmailPartitioningContext(file=io.BytesIO(headers + payload))
    partitioner = _AttachmentPartitioner(ctx.msg, ctx)

    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        start, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        decoded = partitioner._decoded_message_bytes  # pyright: ignore[reportPrivateUsage]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()

    assert decoded == b"abc" * 100_000
    assert peak - start < 4 * len(payload)


def test_partition_email_skips_empty_base64_message():
    outer = EmailMessage()
    outer.set_content("See below.")
    outer.add_attachment(b"", maintype="message", subtype="rfc822", cte="base64")

    elements = partition_email(file=io.BytesIO(outer.as_bytes(policy=email.policy.SMTP)))

    assert [e.text for e in elements] == ["See below."]


@pytest.mark.parametrize("template", ["!{}", "{}="])
def test_partition_email_does_not_decode_invalid_base64_message(template):
    """Invalid characters and excess padding must preserve the original text."""
    outer = EmailMessage()
    outer.set_content("See below.")
    outer.add_attachment(b"", maintype="message", subtype="rfc822")
    part = next(outer.iter_attachments())
    payload = template.format(base64.b64encode(b"Subject: Test\n\nHello").decode("ascii"))
    part.set_payload(payload)

    elements = partition_email(file=io.BytesIO(outer.as_bytes()))

    assert [e.text for e in elements] == ["See below.", payload]


def test_partition_email_partitions_the_messages_of_a_multipart_digest():
    """Each part of a `multipart/digest` is a `message/rfc822` part, i.e. an email in its own right.

    `get_content()` returns an `EmailMessage` for such a part, not `str` or `bytes`.
    """
    elements = partition_email(
        example_doc_path("eml/mime-multipart-digest.eml"), process_attachments=True
    )

    assert elements == [
        NarrativeText("This is the first message in the digest."),
        NarrativeText("This is the second message in the digest."),
        NarrativeText("This is the third message in the digest."),
    ]
    assert [e.metadata.subject for e in elements] == [
        "First Message",
        "Second Message",
        "Third Message",
    ]
    assert all(e.metadata.attached_to_filename == "mime-multipart-digest.eml" for e in elements)


def test_partition_email_partitions_a_message_forwarded_as_an_attachment():
    forwarded = EmailMessage()
    forwarded.set_content("Are we still on for lunch tomorrow at noon?")
    # -- these headers follow "Content-Type:", so libmagic alone would take this for plain text --
    forwarded["From"] = "alice@example.com"
    forwarded["To"] = "bob@example.com"
    forwarded["Subject"] = "Lunch"
    msg = EmailMessage()
    msg.set_content("See the message below.")
    msg.add_attachment(forwarded)

    elements = partition_email(file=io.BytesIO(msg.as_bytes()), process_attachments=True)

    assert elements == [
        NarrativeText("See the message below."),
        NarrativeText("Are we still on for lunch tomorrow at noon?"),
    ]
    assert elements[1].metadata.subject == "Lunch"
    assert elements[1].metadata.sent_from == ["alice@example.com"]


# -- a PNG signature, then a bare CR, a bare LF, a CRLF and non-ASCII bytes --
ATTACHMENT_BYTES = b"\x89PNG\r\n\x1a\n" + b"a\rb\nc\r\nd" + "é".encode()


@pytest.mark.parametrize(
    "file_name",
    [
        # -- email > level-1.eml > attachment --
        "binary-1.png",
        "7bit-1.png",
        "base64-1.png",
        # -- email > level-1.eml > level-2.eml > attachment --
        "binary-2.png",
        "7bit-2.png",
        "base64-2.png",
    ],
)
def test_partition_email_passes_on_the_exact_bytes_of_an_attachment_of_an_attached_email(
    request: FixtureRequest, nested_attached_emails: io.BytesIO, file_name: str
):
    """A non-Base64 attachment keeps its CR and LF bytes, whatever its Content-Transfer-Encoding.

    They are data in such a part, not line breaks, as when its email is partitioned on its own.
    The Base64-encoded attachments are the control.
    """
    received: dict[str | None, bytes] = {}

    def partition_(file: IO[bytes], **kwargs: Any) -> list[Element]:
        received[kwargs["metadata_filename"]] = file.read()
        file.seek(0)
        # -- partition an attached email for real, so its own attachments get here too --
        if kwargs.get("content_type") == "message/rfc822":
            return partition(file=file, **kwargs)
        return []

    function_mock(request, "unstructured.partition.auto.partition", side_effect=partition_)

    partition_email(file=nested_attached_emails, process_attachments=True)

    assert received[file_name] == ATTACHMENT_BYTES


def test_partition_email_skips_a_WEBP_attachment_when_image_dependencies_are_not_installed(
    request: FixtureRequest, caplog: LogCaptureFixture, webp_attachment_email: io.BytesIO
):
    # -- a WEBP partitioner cached by an earlier test would bypass the dependency check --
    _PartitionerLoader._partitioners.pop(FileType.WEBP, None)
    function_mock(
        request,
        "unstructured.partition.auto.dependency_exists",
        side_effect=lambda pkg_name: pkg_name != "unstructured_inference",
    )

    elements = partition_email(file=webp_attachment_email, process_attachments=True)

    assert elements == [NarrativeText("This is an email with a WEBP attachment.")]
    # -- the image partitioner's dependency check skipped it, so it was detected as an image --
    assert "Skipping attachment DA-1p.webp: ImportError: partition_image()" in caplog.text


def test_partition_email_partitions_a_WEBP_attachment_with_partition_image(
    request: FixtureRequest, webp_attachment_email: io.BytesIO
):
    pytest.importorskip("unstructured_inference")
    # -- stub out layout inference and OCR; this test covers routing and metadata --
    function_mock(
        request,
        "unstructured.partition.image.partition_pdf_or_image",
        return_value=[Title("Scanned page")],
    )

    elements = partition_email(
        file=webp_attachment_email,
        metadata_filename="webp-attachment.eml",
        process_attachments=True,
    )

    assert elements == [
        NarrativeText("This is an email with a WEBP attachment."),
        Title("Scanned page"),
    ]
    attachment_element = elements[-1]
    assert attachment_element.metadata.filetype == "image/webp"
    assert attachment_element.metadata.filename == "DA-1p.webp"
    assert attachment_element.metadata.attached_to_filename == "webp-attachment.eml"


# ================================================================================================
# ISOLATED UNIT TESTS
# ================================================================================================


class DescribeEmailPartitionerOptions:
    """Unit-test suite for `unstructured.partition.email.EmailPartitioningContext` objects."""

    # -- .load() ---------------------------------

    def it_provides_a_validating_constructor(self, ctx_args: dict[str, Any]):
        ctx_args["file_path"] = example_doc_path("eml/fake-email.eml")

        ctx = EmailPartitioningContext.load(**ctx_args)

        assert isinstance(ctx, EmailPartitioningContext)

    def but_it_raises_when_no_source_document_was_specified(self, ctx_args: dict[str, Any]):
        with pytest.raises(ValueError, match="no document specified; either a `filename` or `fi"):
            EmailPartitioningContext.load(**ctx_args)

    def and_it_raises_when_a_file_open_for_reading_str_is_used(self, ctx_args: dict[str, Any]):
        ctx_args["file"] = io.StringIO("abcdefg")
        with pytest.raises(ValueError, match="file object must be opened in binary mode"):
            EmailPartitioningContext.load(**ctx_args)

    def and_it_raises_when_an_invalid_content_source_is_specified(self, ctx_args: dict[str, Any]):
        ctx_args["file_path"] = example_doc_path("eml/fake-email.eml")
        ctx_args["content_source"] = "application/json"

        with pytest.raises(ValueError, match="'application/json' is not a valid value for conte"):
            EmailPartitioningContext.load(**ctx_args)

    # -- .bcc_addresses --------------------------

    def it_provides_access_to_the_Bcc_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.bcc_addresses == ["John <john@example.com>", "Mary <mary@example.com>"]

    def but_it_returns_None_when_there_are_no_Bcc_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.bcc_addresses is None

    # -- .body_part ------------------------------

    def it_returns_the_html_body_part_when_there_is_one_by_default(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-different-plain-html.eml"))

        body_part = ctx.body_part

        assert isinstance(body_part, EmailMessage)
        content = body_part.get_content()
        assert isinstance(content, str)
        assert content.startswith("<!DOCTYPE html>")

    def but_it_returns_the_plain_text_body_part_when_there_is_one_when_so_requested(self):
        ctx = EmailPartitioningContext(
            example_doc_path("eml/mime-different-plain-html.eml"), content_source="text/plain"
        )

        body_part = ctx.body_part

        assert isinstance(body_part, EmailMessage)
        content = body_part.get_content()
        assert isinstance(content, str)
        assert content.startswith("This is the text/plain part.")

    def and_it_returns_None_when_the_email_has_no_body(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-body.eml"))
        assert ctx.body_part is None

    # -- .cc_addresses ---------------------------

    def it_provides_access_to_the_Cc_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.cc_addresses == ["Tom <tom@example.com>", "Alice <alice@example.com>"]

    def but_it_returns_None_when_there_are_no_Cc_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.cc_addresses is None

    # -- .content_type_preference ----------------

    @pytest.mark.parametrize(
        ("content_source", "expected_value"),
        [
            ("text/html", ("html", "plain")),
            ("text/plain", ("plain", "html")),
        ],
    )
    def it_knows_whether_the_caller_prefers_the_HTML_or_plain_text_body(
        self, content_source: str, expected_value: tuple[str, ...]
    ):
        ctx = EmailPartitioningContext(content_source=content_source)
        assert ctx.content_type_preference == expected_value

    def and_it_defaults_to_preferring_the_HTML_body(self):
        ctx = EmailPartitioningContext()
        assert ctx.content_type_preference == ("html", "plain")

    # -- .from -----------------------------------

    def it_knows_the_From_address_of_the_email(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-simple.eml"))
        assert ctx.from_address == "sender@example.com"

    # -- .message_id -----------------------------

    def it_provides_access_to_the_Message_ID_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-simple.eml"))
        assert ctx.message_id == "1234567890@example.com"

    def but_it_returns_None_when_there_is_no_Message_ID_header(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.message_id is None

    # -- .metadata_file_path ---------------------

    def it_uses_the_metadata_file_path_arg_value_when_one_was_provided(self):
        ctx = EmailPartitioningContext(metadata_file_path="a/b/c.eml")
        assert ctx.metadata_file_path == "a/b/c.eml"

    def and_it_uses_the_file_path_arg_value_when_metadata_file_path_was_not_provided(self):
        ctx = EmailPartitioningContext(file_path="x/y/z.eml")
        assert ctx.metadata_file_path == "x/y/z.eml"

    def and_it_returns_None_when_neither_file_path_was_provided(self):
        ctx = EmailPartitioningContext()
        assert ctx.metadata_file_path is None

    # -- .metadata_last_modified -----------------

    def it_uses_the_metadata_last_modified_arg_value_when_one_was_provided(self):
        metadata_last_modified = "2023-04-08T12:18:07"
        ctx = EmailPartitioningContext(metadata_last_modified=metadata_last_modified)
        assert ctx.metadata_last_modified == metadata_last_modified

    def and_it_uses_the_msg_Date_header_date_when_metadata_last_modified_was_not_provided(
        self,
    ):
        ctx = EmailPartitioningContext(example_doc_path("eml/simple-rfc-822.eml"))
        assert ctx.metadata_last_modified == "2024-10-01T17:34:56+00:00"

    @pytest.mark.parametrize(
        ("date_format", "expected_date"),
        [
            ("test-iso-8601-date.eml", "2025-07-29T12:42:06+00:00"),
            ("test-rfc2822-date.eml", "2025-07-29T12:42:06+00:00"),
        ],
    )
    def and_it_correctly_parses_various_date_formats_like_the_ones_that_occur_in_the_wild(
        self, date_format: str, expected_date: str
    ):
        ctx = EmailPartitioningContext(example_doc_path(f"eml/{date_format}"))
        assert ctx.metadata_last_modified == expected_date

    def and_it_returns_none_when_date_header_is_invalid(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/test-invalid-date.eml"))
        assert ctx._sent_date is None

    def and_it_falls_back_to_filesystem_last_modified_when_no_Date_header_is_present(
        self, get_last_modified_date_: Mock
    ):
        """Not an expected case as according to RFC 5322, the Date header is required."""
        filesystem_last_modified = "2024-07-09T14:08:17"
        get_last_modified_date_.return_value = filesystem_last_modified

        ctx = EmailPartitioningContext(example_doc_path("eml/rfc822-no-date.eml"))

        assert ctx.metadata_last_modified == filesystem_last_modified

    def and_it_returns_None_when_no_last_modified_is_available(self):
        with open(example_doc_path("eml/rfc822-no-date.eml"), "rb") as f:
            ctx = EmailPartitioningContext(file=f)
            assert ctx.metadata_last_modified is None

    # -- .msg ------------------------------------

    def it_loads_the_email_message_from_the_filesystem_when_a_path_is_provided(self):
        ctx = EmailPartitioningContext(file_path=example_doc_path("eml/simple-rfc-822.eml"))
        assert isinstance(ctx.msg, EmailMessage)

    def and_it_loads_the_email_message_from_a_file_like_object_when_one_is_provided(self):
        with open(example_doc_path("eml/simple-rfc-822.eml"), "rb") as f:
            ctx = EmailPartitioningContext(file=f)
            assert isinstance(ctx.msg, EmailMessage)

    # -- .partitioning_kwargs --------------------

    def it_passes_along_the_kwargs_it_received_on_construction(self):
        kwargs = {"foo": "bar", "baz": "qux"}
        ctx = EmailPartitioningContext(kwargs=kwargs)

        assert ctx.partitioning_kwargs == kwargs

    # -- .process_attachments --------------------

    @pytest.mark.parametrize("process_attachments", [True, False])
    def it_knows_whether_the_caller_wants_to_also_partition_attachments(
        self, process_attachments: bool
    ):
        ctx = EmailPartitioningContext(process_attachments=process_attachments)
        assert ctx.process_attachments == process_attachments

    def but_by_default_it_ignores_attachments(self):
        ctx = EmailPartitioningContext()
        assert ctx.process_attachments is False

    # -- .subject --------------------------------

    def it_provides_access_to_the_email_Subject_as_a_string(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-word-encoded-subject.eml"))
        assert ctx.subject == "Simple email with ☸☿ Unicode subject"

    def but_it_returns_None_when_there_is_no_Subject_header(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-subject.eml"))
        assert ctx.subject is None

    # -- .to_addresses ---------------------------

    def it_provides_access_to_the_To_addresses_when_present(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-multi-to-cc-bcc.eml"))
        assert ctx.to_addresses == ["Bob <bob@example.com>", "Sue <sue@example.com>"]

    def but_it_returns_None_when_there_are_no_To_addresses(self):
        ctx = EmailPartitioningContext(example_doc_path("eml/mime-no-to.eml"))
        assert ctx.to_addresses is None

    # -- fixtures --------------------------------------------------------------------------------

    @pytest.fixture()
    def ctx_args(self) -> dict[str, Any]:
        return {
            "file_path": None,
            "file": None,
            "content_source": "text/html",
            "metadata_file_path": None,
            "metadata_last_modified": None,
            "process_attachments": False,
            "kwargs": {},
        }

    @pytest.fixture()
    def get_last_modified_date_(self, request: FixtureRequest) -> Mock:
        return function_mock(request, "unstructured.partition.email.get_last_modified_date")


# ================================================================================================
# MODULE-LEVEL FIXTURES
# ================================================================================================


@pytest.fixture()
def nested_attached_emails() -> io.BytesIO:
    """An email with an email attached, which in turn has an email attached.

    Each attached email has `ATTACHMENT_BYTES` attached three times: sent with
    Content-Transfer-Encoding "binary", with no Content-Transfer-Encoding header (which means
    "7bit"; these bytes are not, but such parts are found in real mail) and in Base64. Built from
    bytes, since `EmailMessage` would choose its own transfer-encoding.
    """
    attachment_base64 = base64.b64encode(ATTACHMENT_BYTES)
    level_2 = (
        b"From: carol@example.com\r\n"
        b"Subject: Level 2\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-2"\r\n'
        b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the level 2 email.\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="binary-2.png"\r\n'
        b"Content-Transfer-Encoding: binary\r\n"
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="7bit-2.png"\r\n'
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-2\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="base64-2.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b"\r\n" + attachment_base64 + b"\r\n"
        b"--level-2--\r\n"
    )
    level_1 = (
        b"From: bob@example.com\r\n"
        b"Subject: Level 1\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-1"\r\n'
        b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the level 1 email.\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="binary-1.png"\r\n'
        b"Content-Transfer-Encoding: binary\r\n"
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="7bit-1.png"\r\n'
        b"\r\n" + ATTACHMENT_BYTES + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: image/png\r\n"
        b'Content-Disposition: attachment; filename="base64-1.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b"\r\n" + attachment_base64 + b"\r\n"
        b"--level-1\r\n"
        b"Content-Type: message/rfc822\r\n"
        b'Content-Disposition: attachment; filename="level-2.eml"\r\n'
        b"\r\n" + level_2 + b"\r\n"
        b"--level-1--\r\n"
    )
    return io.BytesIO(
        b"From: alice@example.com\r\n"
        b"Subject: Level 0\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="level-0"\r\n'
        b"\r\n"
        b"--level-0\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"This is the email.\r\n"
        b"--level-0\r\n"
        b"Content-Type: message/rfc822\r\n"
        b'Content-Disposition: attachment; filename="level-1.eml"\r\n'
        b"\r\n" + level_1 + b"\r\n"
        b"--level-0--\r\n"
    )


@pytest.fixture()
def webp_attachment_email() -> io.BytesIO:
    """An email with a plain-text body and the example WEBP image attached."""
    msg = EmailMessage()
    msg.set_content("This is an email with a WEBP attachment.")
    with open(example_doc_path("img/DA-1p.webp"), "rb") as f:
        msg.add_attachment(f.read(), maintype="image", subtype="webp", filename="DA-1p.webp")
    return io.BytesIO(msg.as_bytes())
