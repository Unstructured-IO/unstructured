"""Office Math (OMML), the form in which Word and PowerPoint files store an equation, as LaTeX."""

from __future__ import annotations

from lxml import etree

_NAMESPACES = {
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
}
_OFF_VALUES = frozenset(("0", "false", "off"))


def qn(tag: str) -> str:
    """The name lxml uses for `tag`, which has a namespace prefix, such as "m:oMath"."""
    prefix, name = tag.split(":")
    return f"{{{_NAMESPACES[prefix]}}}{name}"


_LATEX_ESCAPES = str.maketrans(
    {
        "\\": "\\backslash ",
        "^": "\\text{\\textasciicircum}",
        "~": "\\sim ",
        **{char: f"\\{char}" for char in "{}%#&_$"},
    }
)

_LATEX_FUNCTIONS = frozenset(
    [
        "arccos",
        "arcsin",
        "arctan",
        "arg",
        "cos",
        "cosh",
        "cot",
        "coth",
        "csc",
        "deg",
        "det",
        "dim",
        "exp",
        "gcd",
        "hom",
        "inf",
        "ker",
        "lg",
        "lim",
        "liminf",
        "limsup",
        "ln",
        "log",
        "max",
        "min",
        "Pr",
        "sec",
        "sin",
        "sinh",
        "sup",
        "tan",
        "tanh",
    ]
)

_LATEX_ACCENTS = {
    "\u0300": "grave",
    "\u0301": "acute",
    "\u0302": "hat",
    "\u0303": "tilde",
    "\u0304": "bar",
    "\u0305": "overline",
    "\u0306": "breve",
    "\u0307": "dot",
    "\u0308": "ddot",
    "\u030a": "mathring",
    "\u030c": "check",
    "\u20d6": "overleftarrow",
    "\u20d7": "vec",
    "\u20db": "dddot",
    "\u20e1": "overleftrightarrow",
    "\u20ee": "underleftarrow",
    "\u20ef": "underrightarrow",
    # -- LibreOffice and pandoc write these in place of the combining mark --
    "`": "grave",
    "´": "acute",
    "^": "hat",
    "~": "tilde",
    "‾": "bar",
    "˘": "breve",
    "˙": "dot",
    "¨": "ddot",
    "ˇ": "check",
}

_LATEX_GROUP_CHARS = {
    ("⏟", "bot"): "underbrace",
    ("⏞", "top"): "overbrace",
    ("→", "bot"): "underrightarrow",
    ("→", "top"): "overrightarrow",
    ("←", "bot"): "underleftarrow",
    ("←", "top"): "overleftarrow",
    ("↔", "bot"): "underleftrightarrow",
    ("↔", "top"): "overleftrightarrow",
}


def latex(e: etree._Element) -> str:
    """The LaTeX of Office Math element `e`, with each symbol kept as the character in the file.

    An element that has no LaTeX form here, such as a box, gives the content of its children.
    """
    tag = e.tag.rpartition("}")[2] if isinstance(e.tag, str) else ""

    def args(name: str) -> list[str]:
        return [latex(child) for child in e.findall(qn(f"m:{name}"))]

    def arg(name: str) -> str:
        return "".join(args(name))

    def prop(name: str, default: str) -> str:
        """The value of property `name` of `e`. Word leaves out one that has its default value."""
        value = e.find(f"{qn(f'm:{tag}Pr')}/{qn(f'm:{name}')}")
        return default if value is None else value.get(qn("m:val"), "")

    def with_scripts(base: str, sub: str = "", sup: str = "") -> str:
        # -- LaTeX rejects a second script on the same base --
        base = f"{{{base}}}" if "_" in base or "^" in base else base or "{}"
        return base + (f"_{{{sub}}}" if sub else "") + (f"^{{{sup}}}" if sup else "")

    def is_brace(base: str) -> bool:
        """True when `base`, the LaTeX of `m:e`, is a brace without a label, and nothing else."""
        content = [c for c in e.iterfind(f"{qn('m:e')}/*") if not c.tag.endswith("Pr")]
        if len(content) != 1 or not base.startswith(("\\underbrace{", "\\overbrace{")):
            return False
        limit = content[0].find(qn("m:lim"))
        return content[0].tag == qn("m:groupChr") or (
            limit is not None and "".join(limit.itertext()).strip() in ("⏟", "⏞")
        )

    # -- a tracked deletion of the structure itself, where the runs in it are deleted too --
    if e.find(f"{qn(f'm:{tag}Pr')}/{qn('m:ctrlPr')}/{qn('w:del')}") is not None:
        return ""

    match tag:
        case "t":
            text = e.text or ""
            ancestors = [a.tag for a in e.iterancestors() if a.tag != qn("w:ins")]
            if text.strip() in _LATEX_FUNCTIONS and qn("m:fName") in ancestors:
                return f"\\{text.strip()}"
            text = text.translate(_LATEX_ESCAPES)
            # -- `&` in a row of an equation array is an alignment point, as it is in LaTeX --
            is_row_text = ancestors[:3] == [qn("m:r"), qn("m:e"), qn("m:eqArr")]
            return text.replace("\\&", "&") if is_row_text else text
        case "br":
            return "\n"
        case "del" | "moveFrom":  # -- tracked deletions, unread here as in the paragraph --
            return ""
        case "fld" if e.get("type") == "mathplaceholder":  # -- "Type equation here." in PPTX --
            return ""
        case "f" if prop("type", "bar") == "noBar":
            return f"{{{arg('num')} \\atop {arg('den')}}}"
        case "f":
            return f"\\frac{{{arg('num')}}}{{{arg('den')}}}"
        case "rad":
            hide_degree = e.find(f"{qn('m:radPr')}/{qn('m:degHide')}")
            degree_hidden = (
                hide_degree is not None and hide_degree.get(qn("m:val")) not in _OFF_VALUES
            )
            degree = "" if degree_hidden else arg("deg")
            degree = f"{{{degree}}}" if "]" in degree else degree
            return "\\sqrt" + (f"[{degree}]" if degree else "") + f"{{{arg('e')}}}"
        case "sSub" | "sSup" | "sSubSup":
            return with_scripts(arg("e"), arg("sub"), arg("sup"))
        case "sPre":
            return with_scripts("", arg("sub"), arg("sup")) + arg("e")
        case "limLow" | "limUpp":
            base, limit = arg("e"), arg("lim")
            script, brace, stack = ("_", "⏟", "under") if tag == "limLow" else ("^", "⏞", "over")
            if not limit:
                return base
            if limit == brace:
                return f"\\{stack}brace{{{base}}}"
            # -- the limit of an operator and the label of a brace are scripts on the command --
            if base[:1] == "\\" and base[1:] in _LATEX_FUNCTIONS or is_brace(base):
                return f"{base}{script}{{{limit}}}"
            return f"\\{stack}set{{{limit}}}{{{base}}}"
        case "nary":
            # -- a hidden limit can still hold content --
            sub, sup = (
                arg(name) if prop(f"{name}Hide", "0") in _OFF_VALUES else ""
                for name in ("sub", "sup")
            )
            return with_scripts(prop("chr", "∫"), sub, sup) + f" {arg('e')}"
        case "func":
            return f"{arg('fName')} {arg('e')}"
        case "d":
            begin, separator, end = (
                prop(name, default).translate(_LATEX_ESCAPES)
                for name, default in (("begChr", "("), ("sepChr", "|"), ("endChr", ")"))
            )
            return begin + separator.join(args("e")) + end
        case "acc":
            char = prop("chr", "\u0302")
            if not char:
                return arg("e")
            command = _LATEX_ACCENTS.get(char, f"overset{{{char.translate(_LATEX_ESCAPES)}}}")
            return f"\\{command}{{{arg('e')}}}"
        case "groupChr":
            char, position = prop("chr", "⏟"), prop("pos", "bot")
            if not char:
                return arg("e")
            stack = "overset" if position == "top" else "underset"
            stack += f"{{{char.translate(_LATEX_ESCAPES)}}}"
            command = _LATEX_GROUP_CHARS.get((char, position), stack)
            return f"\\{command}{{{arg('e')}}}"
        case "phant" if prop("show", "1") in ("0", "off", "false"):
            return ""
        case "bar":
            line = "overline" if prop("pos", "bot") == "top" else "underline"
            return f"\\{line}{{{arg('e')}}}"
        case "m" | "eqArr":
            environment, rows = ("matrix", args("mr")) if tag == "m" else ("aligned", args("e"))
            return f"\\begin{{{environment}}}" + " \\\\ ".join(rows) + f"\\end{{{environment}}}"
        case "mr":
            return " & ".join(args("e"))
        case _:
            return "".join(latex(child) for child in e)
