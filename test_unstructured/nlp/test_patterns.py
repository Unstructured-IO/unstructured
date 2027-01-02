import pytest

from unstructured.nlp.patterns import UNICODE_BULLETS_RE_0W


@pytest.mark.parametrize("dot", ["・", "･"])
def test_UNICODE_BULLETS_RE_0W_does_not_split_at_a_japanese_bullet(dot: str):
    """It also splits inside a line, where this character separates two words."""
    assert UNICODE_BULLETS_RE_0W.split(f"トム{dot}ハンクス") == [f"トム{dot}ハンクス"]
