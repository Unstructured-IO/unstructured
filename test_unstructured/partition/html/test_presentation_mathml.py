import pytest

from unstructured.partition.html import partition_html


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("<mi>x</mi><mo>+</mo><mn>2</mn>", "x+2"),
        ("<mfrac><mi>a</mi><mi>b</mi></mfrac>", r"\frac{a}{b}"),
        (
            "<mfrac><mrow><mn>1</mn><mo>+</mo><msqrt><mn>5</mn></msqrt></mrow><mn>2</mn></mfrac>",
            r"\frac{1+\sqrt{5}}{2}",
        ),
        ("<mroot><mi>x</mi><mn>3</mn></mroot>", r"\sqrt[3]{x}"),
        ("<msup><mi>x</mi><mn>2</mn></msup>", r"{x}^{2}"),
        ("<msub><mi>x</mi><mi>i</mi></msub>", r"{x}_{i}"),
        ("<msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup>", r"{x}_{i}^{2}"),
        ("<mover><mi>x</mi><mo>¯</mo></mover>", r"\overset{¯}{x}"),
        ("<munder><mo>lim</mo><mi>x</mi></munder>", r"\underset{x}{lim}"),
        (
            "<munderover><mo>∑</mo><mi>i</mi><mi>n</mi></munderover>",
            r"\overset{n}{\underset{i}{∑}}",
        ),
        ('<mfenced open="[" close="]" separators=";"><mi>x</mi><mi>y</mi></mfenced>', "[x;y]"),
        (
            "<mtable><mtr><mtd><mn>1</mn></mtd><mtd><mn>2</mn></mtd></mtr>"
            "<mtr><mtd><mn>3</mn></mtd><mtd><mn>4</mn></mtd></mtr></mtable>",
            r"\begin{matrix}1 & 2 \\ 3 & 4\end{matrix}",
        ),
        ("<mi>x</mi><mo>=</mo><mtext>50% &amp; rising</mtext>", r"x=\text{50\% \& rising}"),
        (
            "<semantics><msup><mi>x</mi><mn>2</mn></msup>"
            '"'
            '<annotation encoding="application/other">do not duplicate</annotation></semantics>',
            r"{x}^{2}",
        ),
    ],
)
def test_presentation_mathml_is_retained_without_a_tex_annotation(expression, expected):
    elements = partition_html(
        text=f"<p>Value <math>{expression}</math> remains.</p>", languages=["eng"]
    )

    assert [element.text for element in elements] == [f"Value {expected} remains."]


def test_presentation_mathml_preserves_display_boundary_and_page_number():
    html = (
        '<div data-page-number="3">Before<math display="block">'
        "<mfrac><mi>x</mi><mn>2</mn></mfrac></math>After</div>"
    )

    elements = partition_html(text=html, languages=["eng"])

    assert [element.text for element in elements] == ["Before", r"\frac{x}{2}", "After"]
    assert [element.metadata.page_number for element in elements] == [3, 3, 3]


@pytest.mark.parametrize(
    "expression",
    [
        "<mspace/>",
        "<mtext> </mtext>",
        "<mfenced/>",
        "<msqrt/>",
        "<mtable/>",
        "<mfrac><mrow/><mrow/></mfrac>",
        "<mfrac><mi>x</mi></mfrac>",
        "<mrow><mi>x</mi><maction><mi>y</mi></maction></mrow>",
        '<mfrac linethickness="0"><mi>x</mi><mi>y</mi></mfrac>',
    ],
)
def test_unsupported_or_malformed_math_keeps_existing_visual_fallback(expression):
    html = (
        '<p><span class="katex"><span class="katex-mathml">'
        f"<math>{expression}</math></span>"
        '<span class="katex-html">Visual fallback</span></span></p>'
    )

    assert partition_html(text=html, languages=["eng"])[0].text == "Visual fallback"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        (
            '<span>x²</span><span class="sr-only"><math><mstyle><semantics>'
            '<msup><mi>x</mi><mn>2</mn></msup><annotation encoding="application/x-tex">'
            "x^2</annotation></semantics></mstyle></math></span>",
            "x²",
        ),
        ("<span>x</span><span hidden><math><mi>x</mi></math></span>", "x"),
        (
            '<span>Speed: </span><span class="sr-only"><math alttext="v=d/t"></math></span>',
            "Speed: v=d/t",
        ),
        (
            '<span class="sr-only"><math><semantics><mi>x</mi>'
            '<annotation encoding="application/x-tex">y</annotation></semantics></math></span>'
            '<span class="eqno">(1)</span>',
            "y(1)",
        ),
        (
            '<span class="MathJax"><nobr><span>x</span></nobr>'
            '<span class="MJX_Assistive_MathML"><math><mi>x</mi></math></span></span>',
            "x",
        ),
        ("<span>x</span> plus <span hidden><math><mi>y</mi></math></span>", "x plus y"),
        ('<span><math alttext="x"></math></span><span hidden><math><mi>y</mi></math></span>', "xy"),
    ],
)
def test_paired_hidden_mathml_keeps_one_visible_formula(markup, expected):
    html = f"<p>Value {markup} remains.</p>"
    assert [e.text for e in partition_html(text=html, languages=["eng"])] == [
        f"Value {expected} remains."
    ]


def test_hidden_math_in_table_cell_retains_token_text():
    html = (
        '<table><tr><td><span>Speed: </span><span class="sr-only">'
        "<math><mi>v</mi><mo>=</mo><mi>d</mi></math></span></td></tr></table>"
    )
    assert [e.text for e in partition_html(text=html, languages=["eng"])] == ["Speed: v = d"]
