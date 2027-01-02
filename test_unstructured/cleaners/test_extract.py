import datetime

import pytest

from unstructured.cleaners import extract

EMAIL_META_DATA_INPUT = """from ABC.DEF.local ([ba23::58b5:2236:45g2:88h2]) by
    \n ABC.DEF.local ([68.183.71.12]) with mapi id\
    n 32.88.5467.123; Fri, 26 Mar 2021 11:04:09 +1200"""


def test_get_indexed_match_raises_with_bad_index():
    with pytest.raises(ValueError):
        extract._get_indexed_match("BLAH BLAH BLAH", "BLAH", -1)


def test_get_indexed_match_raises_with_index_too_high():
    with pytest.raises(ValueError):
        extract._get_indexed_match("BLAH BLAH BLAH", "BLAH", 4)


def test_get_indexed_match_no_match_raises_clear_error():
    with pytest.raises(ValueError, match="not found"):
        extract._get_indexed_match("BLAH BLAH BLAH", "XYZ")


def test_extract_text_before_no_match_raises_clear_error():
    with pytest.raises(ValueError, match="not found"):
        extract.extract_text_before("BLAH BLAH BLAH", "XYZ")


def test_extract_text_after_no_match_raises_clear_error():
    with pytest.raises(ValueError, match="not found"):
        extract.extract_text_after("BLAH BLAH BLAH", "XYZ")


def test_get_indexed_match_reports_no_matches():
    with pytest.raises(ValueError, match="The largest index was -1"):
        extract._get_indexed_match("BLAH BLAH BLAH", "XYZ")


def test_get_indexed_match_reports_largest_index():
    with pytest.raises(ValueError, match="The largest index was 2"):
        extract._get_indexed_match("BLAH BLAH BLAH", "BLAH", 7)


def test_extract_text_before():
    text = "Teacher: BLAH BLAH BLAH; Student: BLAH BLAH BLAH!"
    assert extract.extract_text_before(text, "BLAH", 1) == "Teacher: BLAH"


def test_extract_text_after():
    text = "Teacher: BLAH BLAH BLAH; Student: BLAH BLAH BLAH!"
    assert extract.extract_text_after(text, "BLAH;", 0) == "Student: BLAH BLAH BLAH!"


def test_extract_email_address():
    text = "Im Rabn <Im.Rabn@npf.gov.nr>"
    assert extract.extract_email_address(text) == ["im.rabn@npf.gov.nr"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sinead O'Connor <Sinead.O'Connor@example.ie>", ["sinead.o'connor@example.ie"]),
        ("miles.o'brien@example.com", ["miles.o'brien@example.com"]),
        ("write to 'jane@example.com' today", ["jane@example.com"]),
        ("'o'brien@example.com'", ["o'brien@example.com"]),
        ("b'jane@example.com'", ["jane@example.com"]),
        (r"received b'jane@example.com\r\n' from client", ["jane@example.com"]),
        ("rb'miles.o'brien@example.com'", ["miles.o'brien@example.com"]),
        (
            "email IN (N'jane@example.com', N'joe@example.com')",
            ["jane@example.com", "joe@example.com"],
        ),
        ("n'diaye@example.com's inbox", ["n'diaye@example.com"]),
        ("'d'arcy@example.com' and d'arcy@example.com", ["d'arcy@example.com"] * 2),
        ("sendmail -f'bounce@example.com'", ["bounce@example.com"]),
        ("mutt -c'cc@example.com'", ["cc@example.com"]),
        ("certbot -m'admin@example.com'", ["admin@example.com"]),
        ("'mailto:'+'jane@example.com'", ["jane@example.com"]),
        ("'From: '.'jane@example.com'", ["jane@example.com"]),
        ("e'jane@example.com'", ["jane@example.com"]),
        (r"SELECT E'jane@example.com\n'", ["jane@example.com"]),
        ("t'jane@example.com'", ["jane@example.com"]),
        # A name can start like a literal, so the closing quote has to follow the address
        ("n'diaye@example.com is the teams' contact", ["n'diaye@example.com"]),
        ("t'hooft@example.com is the teams' contact", ["t'hooft@example.com"]),
        # An elided word looks the same as a name such as "d'arcy" and is kept
        ("de la part d'alice@example.com", ["d'alice@example.com"]),
    ],
)
def test_extract_email_address_with_apostrophe(text, expected):
    assert extract.extract_email_address(text) == expected


def test_extract_ip_address():
    assert extract.extract_ip_address(EMAIL_META_DATA_INPUT) == [
        "ba23::58b5:2236:45g2:88h2",
        "68.183.71.12",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("from 192.168.1.1.", ["192.168.1.1"]),
        ("0.0.0.0 and 255.255.255.255", ["0.0.0.0", "255.255.255.255"]),
        ("256.1.1.1", []),
        ("1234.5.6.7", []),
        ("1.2.3.4567", []),
    ],
)
def test_extract_ip_address_does_not_cut_numbers_out_of_longer_ones(text, expected):
    assert extract.extract_ip_address(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2001:db8::1", ["2001:db8::1"]),
        ("::1", ["::1"]),
        ("2001:db8::/32", ["2001:db8::"]),
        ("1:2:3:4:5:6:7::", ["1:2:3:4:5:6:7::"]),
        ("fe80::1%eth0", ["fe80::1%eth0"]),
        ("fe80::1%br-lan or fe80::1%eth0.100.", ["fe80::1%br-lan", "fe80::1%eth0.100"]),
        (
            "2001:0DB8:85A3:0000:0000:8A2E:0370:7334",
            ["2001:0DB8:85A3:0000:0000:8A2E:0370:7334"],
        ),
        ("from x.org (x.org [IPv6:2a00:1450:4864:20::22d])", ["2a00:1450:4864:20::22d"]),
        ("[2001:db8::1]:443 or 10.0.0.1:443", ["2001:db8::1", "10.0.0.1"]),
        ("2001:db8::1: refused by ip:2001:db8::2.", ["2001:db8::1", "2001:db8::2"]),
        ("v=spf1 ip6:2001:db8::/32 -all", ["2001:db8::"]),
        ("src:2001:db8::1 dst:2001:db8::2", ["2001:db8::1", "2001:db8::2"]),
        ("source:2001:db8::1 node:2001:db8::2", ["2001:db8::1", "2001:db8::2"]),
        ("inet6:::1 interface:fe80::1", ["::1", "fe80::1"]),
        ("::ffff:192.0.2.1", ["192.0.2.1"]),
        ("fe80::1%eth0-10.0.0.1", ["fe80::1%eth0", "10.0.0.1"]),
        ("2001:db8::1%2C10.0.0.1", ["2001:db8::1", "10.0.0.1"]),
    ],
)
def test_extract_ip_address_finds_ipv6_addresses(text, expected):
    assert extract.extract_ip_address(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "12:34:56",
        "00:1B:44:11:3A:B7",
        "std::vector and Ada::Cafe",
        "a note :: another",
        "1:2:3:4:5:6:7:8:9",
        "1::2::3",
        "12345::1",
        "2001:db8::12345",
        ":::80",
        "tcp6 0 0 :::22 :::* LISTEN",
        "Server listening on :::3000",
    ],
)
def test_extract_ip_address_ignores_text_that_is_not_an_ipv6_address(text):
    assert extract.extract_ip_address(text) == []


def test_extract_ip_address_name():
    assert extract.extract_ip_address_name(EMAIL_META_DATA_INPUT) == [
        "ABC.DEF.local",
        "ABC.DEF.local",
    ]


def test_extract_mapi_id():
    assert extract.extract_mapi_id(EMAIL_META_DATA_INPUT) == ["32.88.5467.123"]


def test_extract_datetimetz():
    assert extract.extract_datetimetz(EMAIL_META_DATA_INPUT) == datetime.datetime(
        2021,
        3,
        26,
        11,
        4,
        9,
        tzinfo=datetime.timezone(datetime.timedelta(seconds=43200)),
    )


def test_extract_datetimetz_keeps_first_timestamp_with_space_padded_day():
    """A padded day in a Received header should not cause a later date to win."""
    text = "Received: relay; Fri,  5 Mar 2021 11:04:09 +1200\nDate: Thu, 4 Mar 2021 10:00:00 +0000"

    assert extract.extract_datetimetz(text) == datetime.datetime(
        2021, 3, 5, 11, 4, 9, tzinfo=datetime.timezone(datetime.timedelta(hours=12))
    )


@pytest.mark.parametrize("prefix", ["Friday,  ", "Sent,  ", "Sent,\t "])
def test_extract_datetimetz_skips_invalid_padded_match(prefix):
    """An invalid padded match should not hide a later timestamp."""
    text = f"{prefix}5 Mar 2021 11:04:09 +1200\nDate: Thu, 4 Mar 2021 10:00:00 +0000"

    assert extract.extract_datetimetz(text) == datetime.datetime(
        2021, 3, 4, 10, tzinfo=datetime.timezone.utc
    )


def test_extract_datetimetz_returns_none_for_invalid_padded_date():
    """Ignore a padded date that cannot exist."""
    assert extract.extract_datetimetz("Fri,  31 Feb 2021 11:04:09 +1200") is None


def test_extract_datetimetz_still_raises_for_invalid_unpadded_date():
    """Keep the original error for a single space after the weekday."""
    with pytest.raises(ValueError):
        extract.extract_datetimetz("Fri, 31 Feb 2021 11:04:09 +1200")


def test_extract_datetimetz_does_not_join_paragraphs():
    """A blank line separates a weekday from unrelated text."""
    assert extract.extract_datetimetz("Fri,\n\n5 Mar 2021 11:04:09 +1200") is None


def test_extract_datetimetz_works_with_no_date():
    assert extract.extract_datetimetz("NO DATE HERE") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("215-867-5309", "215-867-5309"),
        ("Phone Number: +1 215.867.5309", "+1 215.867.5309"),
        ("Phone Number: Just Kidding", ""),
    ],
)
def test_extract_us_phone_number(text, expected):
    phone_number = extract.extract_us_phone_number(text)
    assert phone_number == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Call 215-867-5309 today.", "215-867-5309"),
        ("Reach us at (215) 867-5309.", "(215) 867-5309"),
        ("+1 215.867.5309 is our main line", "+1 215.867.5309"),
        ("Dial 215-867-5309 x12, then wait", "215-867-5309 x12"),
        ("Order 2158675309 shipped on Monday", ""),
        ("Invoice 215-867-5309-22 is overdue", ""),
        ("Serial AB215-867-5309 was recalled", ""),
        ("Read pages 100 to 200 of the manual", ""),
        ("Contact +44 212-555-0100 tomorrow", ""),
        ("Ref 12 345 678 9012 filed", ""),
        ("5555 123 456 7890 ok", ""),
        ("Contact +44  212-555-0100 tomorrow", ""),
        ("Contact +44\t212-555-0100 tomorrow", ""),
        ("Contact +44\xa0212-555-0100 tomorrow", ""),
        ("Contact (+44) 212-555-0100 tomorrow", ""),
        ("Contact +44 (0) 212-555-0100 tomorrow", ""),
        ("Contact +44 (0)212-555-0100 tomorrow", ""),
        ("Call +44 (0)207 946 0958 today", ""),
        ("Contact (+44)212-555-0100 tomorrow", ""),
        ("Ref 12  345 678 9012 filed", ""),
        ("Ref 234 567 8901  2345 filed", ""),
        ("Call (+1) 215-867-5309 today", "215-867-5309"),
        ("Call (+1)215-867-5309 today", "215-867-5309"),
        ("Call 215-867-5309 24 hours a day", "215-867-5309"),
        ("Page 3\n215-867-5309 is our number", "215-867-5309"),
        ("Sizes 100 200 3000 mm. Call 215-867-5309.", "215-867-5309"),
        ("Call 215-867-5309 or 610-555-0199", "610-555-0199"),
        ("Call 215-867-5309 or 610-555-0199.", "215-867-5309"),
    ],
)
def test_extract_us_phone_number_inside_text(text, expected):
    assert extract.extract_us_phone_number(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. Introduction:", ("1", None, None)),
        ("a. Introduction:", ("a", None, None)),
        ("20.3 Morse code ●●●", ("20", "3", None)),
        ("5.3.1 Convolutional Networks ", ("5", "3", "1")),
        ("D.b.C Recurrent Neural Networks", ("D", "b", "C")),
        ("2.b.1 Recurrent Neural Networks", ("2", "b", "1")),
        ("eins. Neural Networks", (None, None, None)),
        ("bb.c Feed Forward Neural Networks", ("bb", "c", None)),
        ("aaa.ccc Metrics", (None, None, None)),
        (" version = 3.8", (None, None, None)),
        ("1 2. 3 4", (None, None, None)),
        ("1) 2. 3 4", (None, None, None)),
        ("2,3. Morse code 3. ●●●", (None, None, None)),
        ("1..2.3 four", (None, None, None)),
        ("Fig. 2: The relationship", (None, None, None)),
        ("23 is everywhere", (None, None, None)),
        ("", (None, None, None)),
        ("   ", (None, None, None)),
        ("\n", (None, None, None)),
    ],
)
def test_extract_ordered_bullets(text, expected):
    assert extract.extract_ordered_bullets(text=text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "https://my-image.jpg",
            (["https://my-image.jpg"]),
        ),
        (
            "https://my-image.png with some text",
            (["https://my-image.png"]),
        ),
        (
            "https://my-image/with/some/path.png",
            (["https://my-image/with/some/path.png"]),
        ),
        (
            "some text https://my-image.jpg with another http://my-image.bmp",
            (["https://my-image.jpg", "http://my-image.bmp"]),
        ),
        (
            "http://not-an-image.com",
            ([]),
        ),
        (
            "some text",
            ([]),
        ),
        (
            "some text https://my-image.JPG with another http://my-image.BMP",
            (["https://my-image.JPG", "http://my-image.BMP"]),
        ),
        (
            "http://my-path-with-CAPS/my-image.JPG",
            (["http://my-path-with-CAPS/my-image.JPG"]),
        ),
        (
            "http://my-path/my%20image.JPG",
            (["http://my-path/my%20image.JPG"]),
        ),
        (
            '<img src="https://x.test/photo.webp"> <img src="https://x.test/b.WEBP?w=800">',
            (["https://x.test/photo.webp", "https://x.test/b.WEBP?w=800"]),
        ),
        # url with reference #
        (
            "https://my-image.jpg#ref",
            (["https://my-image.jpg"]),
        ),
    ],
)
def test_extract_image_urls_from_html(text, expected):
    assert extract.extract_image_urls_from_html(text=text) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://x.test/main.webpack.js",
        "https://x.test/hero.webp.js",
        "https://x.test/hero.webp-loader.js",
        "https://x.test/hero.webp_v2.js",
        "https://x.test/hero.webp/app.js",
        "https://x.test/hero.webp!v2.js",
        "https://x.test/hero.webp$v2.js",
        "https://x.test/hero.webp&v2.js",
        "https://x.test/hero.webp*v2.js",
        "https://x.test/hero.webp,v2.js",
        "https://x.test/hero.webp:v2.js",
        "https://x.test/hero.webp:v2.1.js",
        "https://x.test/hero.webp:v2/app.js",
        "https://x.test/hero.webp(2).js",
        "https://x.test/hero.webp!-v2.js",
        "https://static.webp.example.com/app.js",
        "https://static.webp:8080/app.js",
    ],
)
def test_extract_image_urls_from_html_ignores_webp_inside_a_longer_name(url):
    assert extract.extract_image_urls_from_html(f'<script src="{url}"></script>') == []


@pytest.mark.parametrize(
    "url",
    [
        "https://x.test/hero.png.js",
        "https://x.test/archive.jpg.tar.gz",
        "https://x.test/hero.jpeg-loader.js",
        "https://x.test/anim.gif_v2.mp4",
        "https://x.test/icon.bmp!v2.js",
        "https://x.test/hero.png,v2.js",
        "https://x.test/hero.png,v2.1.js",
        "https://x.test/hero.png:v2.js",
        "https://x.test/hero.jpg:v2/app.js",
        "https://x.test/photo.heic/download",
        # Trade-off: path suffixes and adjacent comma+dotted tokens are indistinguishable
        # from longer paths/filenames and are intentionally rejected.
        "https://x.test/a.png/revision/latest",
        "https://x.test/a.png,example.com",
        "https://static.png.example.com/app.js",
        "https://static.jpg:8080/app.js",
    ],
)
def test_extract_image_urls_from_html_ignores_other_extensions_inside_a_longer_name(url):
    assert extract.extract_image_urls_from_html(f'<script src="{url}"></script>') == []


@pytest.mark.parametrize(
    ("text", "url"),
    [
        ('<img src="https://x.test/a.webp">', "https://x.test/a.webp"),
        ('<img src="https://x.test/a.webp?w=800">', "https://x.test/a.webp?w=800"),
        ('<img src="https://x.test/a.webp#frag">', "https://x.test/a.webp"),
        ('<img src="https://static.webp.test/a.webp">', "https://static.webp.test/a.webp"),
        ("See https://x.test/a.webp.", "https://x.test/a.webp"),
        ("Is it https://x.test/a.webp?", "https://x.test/a.webp"),
        ("(https://x.test/a.webp), then", "https://x.test/a.webp"),
        ("_https://x.test/a.webp_", "https://x.test/a.webp"),
        ("What a photo: https://x.test/a.webp!", "https://x.test/a.webp"),
        ("**https://x.test/a.webp**", "https://x.test/a.webp"),
        ("url(https://x.test/a.webp)no-repeat", "https://x.test/a.webp"),
        ("url(&quot;https://x.test/a.webp&quot;)", "https://x.test/a.webp"),
        ('<img src="https://x.test/hero.webp!v2.webp">', "https://x.test/hero.webp!v2.webp"),
    ],
)
def test_extract_image_urls_from_html_reads_webp_before_a_boundary(text, url):
    assert extract.extract_image_urls_from_html(text) == [url]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('<img src="https://static.png.test/a.png">', ["https://static.png.test/a.png"]),
        ("See https://x.test/a.png.", ["https://x.test/a.png"]),
        ("url(https://x.test/a.jpg)no-repeat", ["https://x.test/a.jpg"]),
        ('<img src="https://x.test/hero.png!v2.png">', ["https://x.test/hero.png!v2.png"]),
        (
            "https://x.test/a.jpg,https://y.test/b.png",
            ["https://x.test/a.jpg", "https://y.test/b.png"],
        ),
        ("https://x.test/a.png,Caption", ["https://x.test/a.png"]),
        ("https://x.test/a.jpg,Caption text", ["https://x.test/a.jpg"]),
        ("https://x.test/a.png,N/A", ["https://x.test/a.png"]),
        ("https://x.test/a.png,12/25/2024", ["https://x.test/a.png"]),
        ("https://x.test/a.webp,800", ["https://x.test/a.webp"]),
        ("https://x.test/a.png,3.14", ["https://x.test/a.png"]),
        ("https://x.test/a.png,Caption,example.com", ["https://x.test/a.png"]),
        ("https://pbs.twimg.com/media/X.jpg:large", ["https://pbs.twimg.com/media/X.jpg"]),
        ("https://pbs.twimg.com/media/X.webp:large", ["https://pbs.twimg.com/media/X.webp"]),
        ("See https://pbs.twimg.com/media/X.jpg:large.", ["https://pbs.twimg.com/media/X.jpg"]),
    ],
)
def test_extract_image_urls_from_html_reads_other_extensions_before_a_boundary(text, expected):
    assert extract.extract_image_urls_from_html(text) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000/static/logo.png",
        "https://example.com:8443/assets/photo.jpg",
        "https://example.edu/~jdoe/figure.gif",
    ],
)
def test_extract_image_urls_from_html_with_port_or_tilde(url):
    assert extract.extract_image_urls_from_html(f'<img src="{url}">') == [url]


@pytest.mark.parametrize(
    ("text", "url"),
    [
        ('<img src="https://x.test/a.png?w=800">', "https://x.test/a.png?w=800"),
        (
            '<img src="https://b.s3.test/a.png?X-Amz-Expires=60&X-Amz-Signature=ab12">',
            "https://b.s3.test/a.png?X-Amz-Expires=60&X-Amz-Signature=ab12",
        ),
        ("<img src='https://x.test/a.jpg?w=1&amp;h=2'>", "https://x.test/a.jpg?w=1&h=2"),
        ('<img src="https://x.test/a.jpg?sig=Zm9v%3D=">', "https://x.test/a.jpg?sig=Zm9v%3D="),
        ('<img src="https://x.test/a.gif?v=2#frag">', "https://x.test/a.gif?v=2"),
        ("See https://x.test/a.png?v=2.", "https://x.test/a.png?v=2"),
        ("Is it https://x.test/a.png?", "https://x.test/a.png"),
        ("(https://x.test/a.png?v=2)", "https://x.test/a.png?v=2"),
    ],
)
def test_extract_image_urls_from_html_keeps_the_query_string(text, url):
    assert extract.extract_image_urls_from_html(text) == [url]


@pytest.mark.parametrize(
    ("text", "urls"),
    [
        ("url(https://x.test/a.png?v=1);color:red", ["https://x.test/a.png?v=1"]),
        ("url(&quot;https://x.test/a.png?w=800&quot;);", ["https://x.test/a.png?w=800"]),
        ("url(https://x.test/a.png?v=1)}.b{color:red}", ["https://x.test/a.png?v=1"]),
        ("[![b](https://x.test/a.png?v=1)](https://ci.test/job)", ["https://x.test/a.png?v=1"]),
        (
            "![a](https://x.test/a.png?v=1)![b](https://y.test/b.png)",
            ["https://x.test/a.png?v=1", "https://y.test/b.png"],
        ),
        (
            "https://x.test/a.png?v=1,https://y.test/b.png",
            ["https://x.test/a.png?v=1", "https://y.test/b.png"],
        ),
        ("**https://x.test/a.png?v=1**", ["https://x.test/a.png?v=1"]),
        ('{\\"src\\": \\"https://x.test/a.png?v=1\\"}', ["https://x.test/a.png?v=1"]),
        ("\u201chttps://x.test/a.png?v=1\u201d", ["https://x.test/a.png?v=1"]),
        ("https://x.test/a.png?a=1&#038;b=2&#x26;c=3", ["https://x.test/a.png?a=1&b=2&c=3"]),
        ("https://x.test/a.png?crop=(0,0,10,10)", ["https://x.test/a.png?crop=(0,0,10,10)"]),
        ("https://x.test/a.png?tag[]", ["https://x.test/a.png?tag[]"]),
        ("https://x.test/a.png?a=1&copy=2", ["https://x.test/a.png?a=1&copy=2"]),
    ],
)
def test_extract_image_urls_from_html_stops_the_query_at_surrounding_text(text, urls):
    assert extract.extract_image_urls_from_html(text) == urls
