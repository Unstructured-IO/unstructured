"""Recover readable MIME text when its optional charset name is unknown."""

import codecs
import email
import email.policy
import io
import warnings
from email.message import EmailMessage

import pytest

from unstructured.file_utils.encoding import EncodingDetectionWarning
from unstructured.partition.email import (
    EmailPartitioningContext,
    _AttachmentPartitioner,
    partition_email,
)


@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize("cte", ["8bit", "base64", "quoted-printable"])
def test_unknown_body_charset_recovers_utf8_content(subtype, cte):
    message = EmailMessage()
    message["From"] = "alice@example.invalid"
    message["To"] = "bob@example.invalid"
    message["Subject"] = "Preserved subject"
    body = "Résumé — café" if subtype == "plain" else "<h1>Résumé — café</h1>"
    message.set_content(body, subtype=subtype, charset="utf-8", cte=cte)
    message.set_param("charset", "unknown-vendor-encoding", replace=True)

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()), process_attachments=False, languages=["fra"]
    )

    assert [element.text for element in elements] == ["Résumé — café"]
    assert elements[0].metadata.subject == "Preserved subject"
    assert elements[0].metadata.sent_from == ["alice@example.invalid"]
    assert elements[0].metadata.sent_to == ["bob@example.invalid"]


@pytest.mark.parametrize("cte", ["8bit", "base64", "quoted-printable"])
def test_unknown_charset_in_a_text_attachment_preserves_decoded_bytes(cte):
    attachment = EmailMessage()
    attachment.set_content("Résumé — café", charset="utf-8", cte=cte)
    attachment.add_header("Content-Disposition", "attachment", filename="note.txt")
    attachment.set_param("charset", "unknown-vendor-encoding", replace=True)
    parsed = email.message_from_bytes(attachment.as_bytes(), policy=email.policy.default)

    partitioner = _AttachmentPartitioner(parsed, EmailPartitioningContext())

    assert partitioner._file_bytes.decode("utf-8") == "Résumé — café\n"
    assert parsed.get_content_charset() == "unknown-vendor-encoding"


@pytest.mark.parametrize("charset", ["windows-31j", "Windows-31J", "x-sjis"])
@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize(
    "text",
    [
        # -- detected as Korean or Chinese --
        "№12 ㍻30年 Ⅲ期",
        # -- detection fails --
        "㈱髙島屋様への納品は③番倉庫からです。№12の案件はⅢ期に延期されました。",
        # -- code page 932 has "～" where Shift_JIS has "〜" --
        "会議は10時～11時です。",
    ],
)
def test_windows_name_of_japanese_text_is_read_as_cp932(charset, subtype, text):
    body = text if subtype == "plain" else f"<p>{text}</p>"
    message = EmailMessage()
    message.set_content(body.encode("cp932"), maintype="text", subtype=subtype, cte="base64")
    message.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert [element.text for element in elements] == [text]


def test_windows_name_of_japanese_text_is_read_as_cp932_in_a_text_attachment():
    attachment = EmailMessage()
    attachment.set_content("№12 ㍻30年 Ⅲ期".encode("cp932"), maintype="text", subtype="plain")
    attachment.set_param("charset", "windows-31j")
    parsed = email.message_from_bytes(attachment.as_bytes(), policy=email.policy.default)

    partitioner = _AttachmentPartitioner(parsed, EmailPartitioningContext())

    assert partitioner._file_bytes.decode("utf-8") == "№12 ㍻30年 Ⅲ期"


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_utf8_text_with_a_japanese_charset_name_unknown_to_python_stays_utf8(bom):
    # -- code page 932 can read these bytes too, as "譚ｱ莠ｬ驛ｽ". That is how Python 3.13 and later,
    # -- which know the name, read them when they are labelled "windows-31j" --
    message = EmailMessage()
    message.set_content(bom + "東京都".encode(), maintype="text", subtype="plain", cte="base64")
    message.set_param("charset", "x-sjis")

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert [element.text for element in elements] == ["東京都"]


def test_undecodable_byte_in_japanese_text_with_a_windows_name_is_replaced():
    message = EmailMessage()
    # -- the second byte of "番" is missing --
    payload = "①番".encode("cp932")[:-1] + "\n髙島屋".encode("cp932")
    message.set_content(payload, maintype="text", subtype="plain", cte="base64")
    message.set_param("charset", "windows-31j")

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert " ".join(element.text for element in elements) == "①\ufffd 髙島屋"


@pytest.mark.parametrize("charset", ["utf-8", "iso-8859-1"])
def test_valid_declared_charset_keeps_its_existing_decoding(charset):
    message = EmailMessage()
    message.set_content("Résumé café", charset=charset, cte="base64")

    elements = partition_email(
        file=io.BytesIO(message.as_bytes()), process_attachments=False, languages=["fra"]
    )

    assert [element.text for element in elements] == ["Résumé café"]


def test_binary_attachment_is_not_decoded_as_text():
    attachment = EmailMessage()
    payload = b"\x00\xff\x80\r\n\x01"
    attachment.set_content(payload, maintype="application", subtype="octet-stream")
    parsed = email.message_from_bytes(attachment.as_bytes(), policy=email.policy.default)

    assert _AttachmentPartitioner(parsed, EmailPartitioningContext())._file_bytes == payload


def _python_knows(charset):
    try:
        codecs.lookup(charset)
    except LookupError:
        return False
    return True


@pytest.mark.parametrize(
    "charset",
    [
        pytest.param(
            "windows-31j",
            marks=pytest.mark.skipif(
                _python_knows("windows-31j"), reason="Python 3.13+ decodes this name itself"
            ),
        ),
        "x-sjis",
    ],
)
@pytest.mark.parametrize("subtype", ["plain", "html"])
@pytest.mark.parametrize(
    ("bom", "encoding", "text"),
    [
        (codecs.BOM_UTF16_LE, "utf-16-le", "3月の請求書 №12"),
        (codecs.BOM_UTF16_BE, "utf-16-be", "3月の請求書 №12"),
        (codecs.BOM_UTF32_LE, "utf-32-le", "3月の請求書 №12"),
        (codecs.BOM_UTF32_BE, "utf-32-be", "3月の請求書 №12"),
        # -- no NUL in these bytes, so only the BOM shows the encoding --
        (codecs.BOM_UTF16_LE, "utf-16-le", "東京都"),
        # -- no BOM, but there is a NUL in the digits and the space --
        (b"", "utf-16-le", "3月の請求書 №12"),
        (b"", "utf-16-be", "3月の請求書 №12"),
        # -- no BOM and no NUL in the plain text, but bytes that cp932 text does not have --
        (b"", "utf-16-le", "請求書を送ります。"),
        (b"", "utf-16-be", "請求書を送ります。"),
        (b"", "utf-16-le", "東京都"),
        (b"", "utf-16-be", "東京都"),
        # -- the same, where only the kana show the encoding --
        (b"", "utf-16-le", "お知らせ"),
        (b"", "utf-16-be", "お知らせ"),
        # -- the same, with neither such a byte nor kana --
        (b"", "utf-16-le", "請求書納品"),
        (b"", "utf-16-be", "請求書納品"),
        (b"", "utf-16-le", "見積書"),
        (b"", "utf-16-be", "見積書"),
        (b"", "utf-16-le", "公司产品"),
        (b"", "utf-16-be", "公司产品"),
        # -- all bytes are ASCII --
        (b"", "iso2022_jp", "3月の請求書を送ります。"),
        # -- cp932 can decode these bytes too, as half-width katakana and other characters --
        (b"", "euc_jp", "お世話になっております。製品の説明書です。"),
        # -- cp932 cannot decode these bytes --
        (b"", "euc_jp", "お世話になっております。東京都の製品の説明書です。"),
    ],
)
def test_text_in_another_encoding_with_a_windows_name_of_japanese_text_is_still_detected(
    charset, subtype, bom, encoding, text
):
    body = text if subtype == "plain" else f"<p>{text}</p>"
    message = EmailMessage()
    payload = bom + body.encode(encoding)
    message.set_content(payload, maintype="text", subtype=subtype, cte="base64")
    message.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert [element.text for element in elements] == [text]


def test_euc_jp_text_attachment_with_a_windows_name_of_japanese_text_is_still_detected():
    text = "お世話になっております。製品の説明書です。"
    attachment = EmailMessage()
    attachment.set_content(text.encode("euc_jp"), maintype="text", subtype="plain")
    attachment.set_param("charset", "x-sjis")
    parsed = email.message_from_bytes(attachment.as_bytes(), policy=email.policy.default)

    partitioner = _AttachmentPartitioner(parsed, EmailPartitioningContext())

    assert partitioner._file_bytes.decode("utf-8") == text


@pytest.mark.parametrize("charset", ["windows-31j", "x-sjis"])
@pytest.mark.parametrize(
    ("payload", "text"),
    [
        # -- half-width katakana: EUC-JP can decode these bytes too, as kanji --
        ("ｶﾌﾞｼｷｶﾞｲｼｬ ﾔﾏﾀﾞ".encode("cp932"), "ｶﾌﾞｼｷｶﾞｲｼｬ ﾔﾏﾀﾞ"),
        # -- the second byte of "熙" is missing, and no byte that is left is one EUC-JP never has --
        ("ﾔﾏﾀﾞ 熙".encode("cp932")[:-1] + b"\n" + "ﾀﾛｳ".encode("cp932"), "ﾔﾏﾀﾞ \ufffd ﾀﾛｳ"),
        # -- detected as UTF-16, the second one with kana in the result --
        ("について 3月".encode("cp932"), "について 3月"),
        ("10時、A0".encode("cp932"), "10時、A0"),
        ("№12".encode("cp932"), "№12"),
        # -- the same, where the second byte of the last character is missing --
        ("ご確認ください 会議".encode("cp932")[:-1], "ご確認ください 会\ufffd"),
        # -- the same, where the second byte of "あ" has become a control character --
        (b"\x82\x01" + "りがとうございます。".encode("cp932"), "\ufffd\x01りがとうございます。"),
    ],
)
def test_cp932_text_that_could_be_euc_jp_or_utf_16_is_read_as_cp932(charset, payload, text):
    message = EmailMessage()
    message.set_content(payload, maintype="text", subtype="plain", cte="base64")
    message.set_param("charset", charset)

    elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert " ".join(element.text for element in elements) == text


@pytest.mark.parametrize(
    ("payload", "text", "used_encodings"),
    [
        ("請求書納品".encode("utf-16-le"), "請求書納品", ["utf-16-le"]),
        ("請求書納品".encode("utf-16-be"), "請求書納品", ["utf-16-be"]),
        (
            "お世話になっております。製品の説明書です。".encode("euc_jp"),
            "お世話になっております。製品の説明書です。",
            ["euc-jis-2004"],
        ),
        # -- detected as UTF-16, but read as cp932 --
        ("について 3月".encode("cp932"), "について 3月", []),
        ("№12".encode("cp932"), "№12", []),
        (
            b"\x82\x01" + "りがとうございます。".encode("cp932"),
            "\ufffd\x01りがとうございます。",
            [],
        ),
        # -- detected as another encoding, but read as cp932 --
        ("ｶﾌﾞｼｷｶﾞｲｼｬ ﾔﾏﾀﾞ".encode("cp932"), "ｶﾌﾞｼｷｶﾞｲｼｬ ﾔﾏﾀﾞ", []),
    ],
)
def test_a_detected_encoding_is_only_warned_about_when_it_is_used(payload, text, used_encodings):
    message = EmailMessage()
    message.set_content(payload, maintype="text", subtype="plain", cte="base64")
    message.set_param("charset", "x-sjis")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        elements = partition_email(file=io.BytesIO(message.as_bytes()))

    assert " ".join(element.text for element in elements) == text
    messages = [str(w.message) for w in caught if w.category is EncodingDetectionWarning]
    assert [m.split("'")[1] for m in messages] == used_encodings
