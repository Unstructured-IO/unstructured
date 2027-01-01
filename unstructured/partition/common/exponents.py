"""Keeps an exponent recognizable where superscript formatting is lost in plain text."""

from __future__ import annotations

import itertools
import re
from typing import Any, Iterable

# -- "10", alone or after a factor like in "5x10", but not the end of "110", "2.10" or "$10" --
_POWER_OF_TEN_BASE_REGEX = re.compile(r"(?:(?<![\w.,$\u20ac\u00a3\u00a5])|(?<=\d[xX]))10\Z")

# -- a hyphen, minus sign or en dash can each be typed as the minus --
_INTEGER_REGEX = re.compile(r"(?P<sign>[+\-\u2212\u2013]?)(?P<digits>\d{1,3})(?P<space>\s*)")


def exponent_text(base: str, superscript: str) -> str | None:
    """`superscript` as "^5" or "^{-3}" when it is an exponent of the text in `base`, else `None`.

    Footnote marks and ordinals are superscripts too, so only an integer that has a sign or
    follows a base of exactly 10 is an exponent.
    """
    match = _INTEGER_REGEX.fullmatch(superscript)
    if match is None:
        return None
    sign, digits, space = match.group("sign", "digits", "space")
    if sign:
        is_exponent = base[-1:].isalnum() or base[-1:] in (")", "]")
        return f"^{{{sign}{digits}}}{space}" if is_exponent else None
    return f"^{digits}{space}" if _POWER_OF_TEN_BASE_REGEX.search(base) else None


def render_exponent_runs(runs: Iterable[tuple[Any, bool]]) -> None:
    """Rewrite the text of each exponent in `runs`, the (run, is_superscript) pairs of a paragraph.

    An exponent can be split over several runs, like "-" and "3". A run of `None` stands for
    content that separates the text before it from the text after it.
    """
    base = ""
    for is_superscript, group in itertools.groupby(runs, key=lambda pair: pair[1]):
        members = [run for run, _ in group]
        text = "".join("\n" if run is None else run.text for run in members)
        if is_superscript and (exponent := exponent_text(base, text)):
            members[0].text = exponent
            for run in members[1:]:
                run.text = ""
        base = text
