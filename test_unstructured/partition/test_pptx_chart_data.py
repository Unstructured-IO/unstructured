from io import BytesIO

import pytest
from lxml import etree
from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.oxml.ns import qn
from pptx.util import Inches

from unstructured.documents.elements import PageBreak, Table, Title
from unstructured.partition.pptx import partition_pptx


def chart_deck(chart_type=XL_CHART_TYPE.COLUMN_CLUSTERED, *, hierarchical=False, slide_title=None):
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5 if slide_title else 6])
    if slide_title:
        slide.shapes.title.text = slide_title
    data = CategoryChartData()
    if hierarchical:
        north = data.add_category("North")
        north.add_sub_category("Online")
        north.add_sub_category("Retail")
        south = data.add_category("South")
        south.add_sub_category("Online")
    else:
        data.categories = ["East & West", "<Central>", "South"]
    data.add_series("Sales <USD>", [0, 2.5, None])
    if chart_type not in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT):
        data.add_series("Profit", [-1, None, 4])
    shape = slide.shapes.add_chart(chart_type, Inches(1), Inches(1), Inches(5), Inches(4), data)
    shape.chart.has_title = True
    shape.chart.chart_title.text_frame.text = "Quarterly results"
    return presentation, shape


def save(presentation):
    output = BytesIO()
    presentation.save(output)
    return output.getvalue()


def table_cells(table):
    return [
        ["".join(cell.itertext()) for cell in row]
        for row in etree.fromstring(table.metadata.text_as_html.encode()).xpath(".//tr")
    ]


@pytest.mark.parametrize(
    "chart_type",
    [
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        XL_CHART_TYPE.LINE,
        XL_CHART_TYPE.AREA,
        XL_CHART_TYPE.PIE,
        XL_CHART_TYPE.DOUGHNUT,
        XL_CHART_TYPE.RADAR,
    ],
)
@pytest.mark.parametrize("infer_table_structure", [False, True])
def test_category_chart_titles_and_cached_values_are_retained(chart_type, infer_table_structure):
    presentation, _ = chart_deck(chart_type)
    payload = save(presentation)
    source = BytesIO(payload)

    elements = partition_pptx(
        file=source,
        infer_table_structure=infer_table_structure,
        starting_page_number=7,
        languages=["eng"],
    )

    assert [type(element) for element in elements] == [Title, Table]
    title, table = elements
    assert title.text == "Quarterly results"
    assert all(element.metadata.page_number == 7 for element in elements)
    assert "Sales <USD>" in table.text
    assert "East & West" in table.text
    assert "0" in table.text
    assert "2.5" in table.text
    assert "None" not in table.text
    if infer_table_structure:
        expected = [
            ["Category", "Sales <USD>"],
            ["East & West", "0"],
            ["<Central>", "2.5"],
            ["South", ""],
        ]
        if chart_type not in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT):
            for row, value in zip(expected, ["Profit", "-1", "", "4"]):
                row.append(value)
        assert table_cells(table) == expected
    else:
        assert table.metadata.text_as_html is None
    assert source.getvalue() == payload


@pytest.mark.parametrize("source", ["file", "filename"])
def test_hierarchical_categories_preserve_each_level_and_alignment(tmp_path, source):
    presentation, _ = chart_deck(hierarchical=True)
    payload = save(presentation)
    path = tmp_path / "hierarchical.pptx"
    path.write_bytes(payload)
    kwargs = {"file": BytesIO(payload)} if source == "file" else {"filename": str(path)}

    _, table = partition_pptx(**kwargs, languages=["eng"])

    assert table_cells(table) == [
        ["Category 1", "Category 2", "Sales <USD>", "Profit"],
        ["North", "Online", "0", "-1"],
        ["North", "Retail", "2.5", ""],
        ["South", "Online", "", "4"],
    ]


@pytest.mark.parametrize("hierarchical", [False, True])
def test_another_series_can_cache_the_same_category_reference(hierarchical):
    """Omitting one copy of a shared cache should leave the extracted table unchanged."""
    presentation, shape = chart_deck(hierarchical=hierarchical)
    _, expected = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    cache_tag = "multiLvlStrCache" if hierarchical else "strCache"
    cache = shape.chart._chartSpace.xpath(f".//c:ser[1]/c:cat/*/c:{cache_tag}")[0]
    cache.getparent().remove(cache)

    _, table = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table.text == expected.text
    assert table_cells(table) == table_cells(expected)


@pytest.mark.parametrize("different", ["range", "type"])
def test_uncached_categories_do_not_borrow_labels_from_other_references(different):
    """A different range or reference type cannot supply the first series' categories."""
    presentation, shape = chart_deck()
    reference = shape.chart._chartSpace.xpath(".//c:ser[1]/c:cat/c:strRef")[0]
    reference.remove(reference.find(qn("c:strCache")))
    if different == "range":
        reference.find(qn("c:f")).text = "Sheet1!$D$2:$D$4"
    else:
        reference.tag = qn("c:numRef")

    _, table = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(table)[1:] == [["", "0", "-1"], ["", "2.5", ""], ["", "", "4"]]


@pytest.mark.parametrize("failure", ["duplicate", "size", "empty", "stray", "cells", "chars"])
def test_unusable_borrowed_categories_preserve_the_value_table(monkeypatch, failure):
    """A failed recovery must spend neither a second point scan nor extra output budget."""
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck(hierarchical=True)
    space = shape.chart._chartSpace
    first, second = space.xpath(".//c:cat//c:multiLvlStrCache")
    first.getparent().remove(first)
    if failure == "duplicate":
        second.findall(qn("c:lvl"))[0].findall(qn("c:pt"))[1].set("idx", "0")
        # The rejected candidate would consume all 16 cells without a separate budget.
        monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 16)
    elif failure == "size":
        second.find(qn("c:ptCount")).set("val", "100001")
    elif failure == "empty":
        for level in second.findall(qn("c:lvl")):
            level.clear()
    elif failure == "stray":
        second.findall(qn("c:lvl"))[1].find(qn("c:pt")).set("idx", "3")
    elif failure == "cells":
        monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 12)
    else:
        second.find(f".//{qn('c:v')}").text = "x" * 200
        # Leave exactly enough for the title and the unlabelled table.
        fields = ["Quarterly results", "Category", "Sales <USD>", "Profit", "0", "2.5", "-1", "4"]
        monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CHARS", 6 * sum(map(len, fields)))

    point_count = len(space.xpath(".//c:plotArea//c:pt"))
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_POINTS", point_count)
    _, table = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(table) == [
        ["Category", "Sales <USD>", "Profit"],
        ["", "0", "-1"],
        ["", "2.5", ""],
        ["", "", "4"],
    ]


@pytest.mark.parametrize("skip", ["range", "duplicate", "empty", "stray", "no-count"])
def test_numeric_labels_can_be_recovered_from_a_third_series(skip):
    """Skip unrelated or malformed copies before using a matching numeric reference."""
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    data = CategoryChartData()
    data.categories = [10, 20]
    for name in ("A", "B", "C"):
        data.add_series(name, [1, 2])
    shape = slide.shapes.add_chart(
        XL_CHART_TYPE.LINE, Inches(1), Inches(1), Inches(5), Inches(4), data
    )
    first, second, _ = shape.chart._chartSpace.xpath(".//c:cat/c:numRef")
    first.remove(first.find(qn("c:numCache")))
    if skip == "range":
        second.find(qn("c:f")).text = "Sheet1!$E$2:$E$3"
        second.find(f".//{qn('c:v')}").text = "99"
    elif skip == "empty":
        cache = second.find(qn("c:numCache"))
        for point in cache.findall(qn("c:pt")):
            cache.remove(point)
    elif skip == "stray":
        second.findall(f".//{qn('c:pt')}")[1].set("idx", "2")
    elif skip == "no-count":
        cache = second.find(qn("c:numCache"))
        cache.remove(cache.find(qn("c:ptCount")))
        cache.find(f".//{qn('c:v')}").text = "99"
    else:
        second.findall(f".//{qn('c:pt')}")[1].set("idx", "0")

    (table,) = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(table)[1:] == [["10", "1", "1", "1"], ["20", "2", "2", "2"]]


@pytest.mark.parametrize("case", ["invalid", "too-wide", "empty"])
def test_rejected_charts_do_not_materialize_empty_series(monkeypatch, case):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck(hierarchical=True)
    space = shape.chart._chartSpace
    for val in space.xpath(".//c:ser/c:val"):
        val.getparent().remove(val)
    if case == "invalid":
        space.xpath(".//c:cat//c:ptCount")[0].set("val", "-1")
    elif case == "too-wide":
        monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 15)
    else:
        for level in space.xpath(".//c:cat//c:lvl"):
            level.clear()

    def unexpected_read(cache):
        pytest.fail("The plot should have been rejected before reading individual points")

    monkeypatch.setattr(pptx_partitioner, "_chart_cache_points", unexpected_read)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [type(element) for element in elements] == [Title]


def test_multiple_plots_keep_independent_category_series_tables():
    presentation, first = chart_deck()
    _, second = chart_deck(XL_CHART_TYPE.LINE, hierarchical=True)
    line_plot = second.chart._chartSpace.xpath(".//c:lineChart")[0]
    first.chart._chartSpace.xpath(".//c:plotArea")[0].insert(1, line_plot)

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert [type(element) for element in elements] == [Title, Table, Table]
    assert table_cells(elements[1])[1][0] == "East & West"
    assert table_cells(elements[2])[1][:2] == ["North", "Online"]


def test_chart_data_can_be_disabled():
    presentation, _ = chart_deck()

    assert partition_pptx(file=BytesIO(save(presentation)), include_chart_data=False) == []


def test_chart_without_title_is_not_mutated_to_add_one():
    presentation, shape = chart_deck()
    shape.chart.has_title = False
    payload = save(presentation)
    source = BytesIO(payload)

    elements = partition_pptx(file=source, languages=["eng"])

    assert len(elements) == 1
    assert isinstance(elements[0], Table)
    assert not shape.chart.has_title
    assert source.getvalue() == payload


def test_xy_charts_keep_the_title_without_mislabeling_coordinates_as_categories():
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    data = XyChartData()
    data.add_series("Observations").add_data_point(10, 20)
    shape = slide.shapes.add_chart(
        XL_CHART_TYPE.XY_SCATTER, Inches(1), Inches(1), Inches(5), Inches(4), data
    )
    shape.chart.has_title = True
    shape.chart.chart_title.text_frame.text = "Observations by position"

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert [element.text for element in elements] == ["Observations by position"]
    assert isinstance(elements[0], Title)


@pytest.mark.parametrize("include_off_slide_shapes", [False, True])
def test_chart_extraction_obeys_existing_off_slide_shape_option(include_off_slide_shapes):
    presentation, shape = chart_deck()
    shape.left = Inches(30)

    elements = partition_pptx(
        file=BytesIO(save(presentation)),
        include_off_slide_shapes=include_off_slide_shapes,
        languages=["eng"],
    )

    assert len(elements) == (2 if include_off_slide_shapes else 0)


def test_unsupported_plot_does_not_discard_the_chart_title_or_following_text(caplog):
    presentation, shape = chart_deck()
    plot = shape.chart._chartSpace.xpath(".//c:barChart")[0]
    plot.tag = "{http://schemas.openxmlformats.org/drawingml/2006/chart}surfaceChart"
    slide = presentation.slides[0]
    slide.shapes.add_textbox(Inches(1), Inches(5), Inches(5), Inches(1)).text = "Following content"

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert [element.text for element in elements] == ["Quarterly results", "Following content"]
    assert "Skipping unsupported PPTX chart plot" in caplog.text


@pytest.mark.parametrize(("index", "expected"), [(2, True), (3, False)])
def test_chart_size_is_bounded_before_expanding_cache_values(monkeypatch, index, expected, caplog):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    shape.chart._chartSpace.xpath(".//c:cat//c:pt")[2].set("idx", str(index))
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 12)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert any(isinstance(element, Table) for element in elements) == expected
    assert ("presentation budget" in caplog.text) != expected


@pytest.mark.parametrize("source", ["cat", "val"])
def test_excessive_declared_cache_size_is_skipped(source):
    presentation, shape = chart_deck()
    shape.chart._chartSpace.xpath(f".//c:{source}//c:ptCount")[0].set("val", "1000000000")
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [element.text for element in elements] == ["Quarterly results"]


def test_chart_cell_budget_is_shared_by_its_plots(monkeypatch, caplog):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    _, second = chart_deck(XL_CHART_TYPE.LINE)
    line_plot = second.chart._chartSpace.xpath(".//c:lineChart")[0]
    shape.chart._chartSpace.xpath(".//c:plotArea")[0].insert(1, line_plot)
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 18, raising=False)

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert [type(element) for element in elements] == [Title, Table]
    assert table_cells(elements[1])[1] == ["East & West", "0", "-1"]
    assert "presentation budget" in caplog.text


def test_empty_numeric_points_preserve_positions_and_following_content():
    presentation, shape = chart_deck()
    shape.chart._chartSpace.xpath(".//c:ser[1]/c:val//c:pt[@idx='1']/c:v")[0].text = None
    presentation.slides[0].shapes.add_textbox(
        Inches(1), Inches(6), Inches(5), Inches(1)
    ).text = "Following content"

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(elements[1]) == [
        ["Category", "Sales <USD>", "Profit"],
        ["East & West", "0", "-1"],
        ["<Central>", "", ""],
        ["South", "", "4"],
    ]
    assert elements[-1].text == "Following content"


def test_sparse_hierarchical_categories_preserve_leaf_indices():
    presentation, shape = chart_deck(hierarchical=True)
    leaf = shape.chart._chartSpace.xpath(".//c:cat//c:lvl[1]/c:pt[@idx='1']")[0]
    leaf.getparent().remove(leaf)

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(elements[1]) == [
        ["Category 1", "Category 2", "Sales <USD>", "Profit"],
        ["North", "Online", "0", "-1"],
        ["North", "", "2.5", ""],
        ["South", "Online", "", "4"],
    ]


def test_chart_title_keeps_the_slide_title_as_ancestor():
    presentation, _ = chart_deck(slide_title="Financials")
    presentation.slides[0].shapes.add_textbox(
        Inches(1), Inches(6), Inches(5), Inches(1)
    ).text = "Next section"

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    slide, chart, _, following = elements

    assert slide.text == "Financials"
    assert chart.metadata.category_depth == 1
    assert chart.metadata.parent_id == slide.id
    assert following.metadata.parent_id == slide.id


def test_literal_series_names_remain_distinct():
    presentation, shape = chart_deck()
    for tx, name in zip(shape.chart._chartSpace.xpath(".//c:ser/c:tx"), ["Revenue", "Costs"]):
        for child in list(tx):
            tx.remove(child)
        etree.SubElement(tx, qn("c:v")).text = name

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert table_cells(elements[1])[0] == ["Category", "Revenue", "Costs"]


@pytest.mark.parametrize("scatter", [False, True])
def test_cached_reference_titles_are_retained_without_external_reads(scatter):
    if scatter:
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        data = XyChartData()
        data.add_series("Observations").add_data_point(10, 20)
        shape = slide.shapes.add_chart(
            XL_CHART_TYPE.XY_SCATTER, Inches(1), Inches(1), Inches(5), Inches(4), data
        )
        shape.chart.has_title = True
        shape.chart.chart_title.text_frame.text = "Old title"
    else:
        presentation, shape = chart_deck()
    tx = shape.chart._chartSpace.xpath("./c:chart/c:title/c:tx")[0]
    for child in list(tx):
        tx.remove(child)
    reference = etree.SubElement(tx, qn("c:strRef"))
    etree.SubElement(reference, qn("c:f")).text = "[unavailable.xlsx]Sheet1!$A$1"
    cache = etree.SubElement(reference, qn("c:strCache"))
    etree.SubElement(cache, qn("c:ptCount"), val="1")
    point = etree.SubElement(cache, qn("c:pt"), idx="0")
    etree.SubElement(point, qn("c:v")).text = "Cached title"
    payload = save(presentation)
    source = BytesIO(payload)

    elements = partition_pptx(file=source, languages=["eng"])

    assert elements[0].text == "Cached title"
    assert isinstance(elements[0], Title)
    assert source.getvalue() == payload


@pytest.mark.parametrize(
    "tag", ["bar3DChart", "pie3DChart", "line3DChart", "ofPieChart", "stockChart"]
)
def test_xml_plots_preserve_raw_values_without_categories(tag):
    presentation, shape = chart_deck()
    plot = shape.chart._chartSpace.xpath(".//c:barChart")[0]
    plot.tag = qn("c:" + tag)
    for cat in plot.xpath("./c:ser/c:cat"):
        cat.getparent().remove(cat)
    values = plot.xpath("./c:ser[1]/c:val//c:v")
    values[0].text = "#N/A"
    values[1].text = "12345678901234567890.123456"
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert table_cells(elements[1])[1:] == [
        ["", "#N/A", "-1"],
        ["", "12345678901234567890.123456", ""],
        ["", "", "4"],
    ]


def test_missing_chart_relationship_keeps_following_content():
    presentation, shape = chart_deck()
    slide = presentation.slides[0]
    rel = shape._element.xpath(".//c:chart")[0].get(qn("r:id"))
    slide.part.drop_rel(rel)
    slide.shapes.add_textbox(Inches(1), Inches(5), Inches(5), Inches(1)).text = "After"
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [element.text for element in elements] == ["After"]


def test_chart_budget_spans_shapes_and_retains_titles(monkeypatch):
    from copy import deepcopy

    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    for _ in range(2):
        shape._element.addnext(deepcopy(shape._element))
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 12)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [type(element) for element in elements] == [Title, Table, Title, Title]
    assert len(table_cells(elements[1])) == 4


def test_repeated_outer_labels_are_charged_before_expansion(monkeypatch, caplog):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck(hierarchical=True)
    space = shape.chart._chartSpace
    space.xpath(".//c:cat//c:lvl[2]/c:pt/c:v")[0].text = "x" * 200
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CHARS", 6 * 350)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [element.text for element in elements] == ["Quarterly results"]
    assert "presentation budget" in caplog.text


def test_repeated_frames_share_title_budget(monkeypatch, caplog):
    from copy import deepcopy

    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    shape.chart.chart_title.text_frame.text = "x" * 200
    shape._element.addnext(deepcopy(shape._element))
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CHARS", 6 * 350)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert sum(isinstance(element, Title) for element in elements) == 1
    assert "presentation budget" in caplog.text


def _add_small_chart(presentation):
    data = CategoryChartData()
    data.categories = ["A"]
    data.add_series("B", [1])
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_chart(XL_CHART_TYPE.PIE, Inches(1), Inches(1), Inches(4), Inches(3), data)


def test_duplicate_points_still_consume_scan_budget(monkeypatch, caplog):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    space = shape.chart._chartSpace
    space.xpath(".//c:cat//c:pt")[1].set("idx", "0")
    _add_small_chart(presentation)
    count = len(space.xpath(".//c:plotArea//c:pt"))
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_POINTS", count)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [type(element) for element in elements] == [Title, PageBreak]
    assert "Skipping unsupported PPTX chart plot" in caplog.text
    assert "presentation budget" in caplog.text


@pytest.mark.parametrize("failure", ["duplicate", "text"])
def test_rejected_plot_preserves_output_for_later_charts(monkeypatch, failure):
    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    space = shape.chart._chartSpace
    if failure == "duplicate":
        space.xpath(".//c:cat//c:pt")[1].set("idx", "0")
    else:
        space.xpath(".//c:cat//c:pt/c:v")[0].text = "x" * 500
    _add_small_chart(presentation)
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CELLS", 12)
    monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CHARS", 6 * 60)

    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert [type(element) for element in elements] == [Title, PageBreak, Table]
    assert table_cells(elements[2])[-1] == ["A", "1"]


@pytest.mark.parametrize("case", ["empty", "long-title"])
def test_shared_chart_part_is_read_once(monkeypatch, case):
    from copy import deepcopy

    import unstructured.partition.pptx as pptx_partitioner

    presentation, shape = chart_deck()
    if case == "empty":
        for point in shape.chart._chartSpace.xpath(".//c:pt"):
            point.getparent().remove(point)
    else:
        shape.chart.chart_title.text_frame.text = "x" * 500
        monkeypatch.setattr(pptx_partitioner, "_MAX_CHART_CHARS", 6 * 100)
    for _ in range(40):
        shape._element.addnext(deepcopy(shape._element))
    partitioner = pptx_partitioner._PptxPartitioner
    original = partitioner._read_chart_part
    reads = []

    def count_reads(self, chart):
        reads.append(chart.part)
        return original(self, chart)

    monkeypatch.setattr(partitioner, "_read_chart_part", count_reads)
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert len(reads) == 1
    if case == "empty":
        assert [type(element) for element in elements] == [Title] * 41
    else:
        assert not any(isinstance(element, Title) for element in elements)


def test_missing_chart_preserves_following_text():
    presentation, shape = chart_deck()
    space = shape.chart._chartSpace
    space.remove(space.xpath("./c:chart")[0])
    presentation.slides[0].shapes.add_textbox(
        Inches(1), Inches(6), Inches(5), Inches(1)
    ).text = "Following content"
    elements = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])
    assert [element.text for element in elements] == ["Following content"]


def test_chart_table_text_preserves_row_boundaries_and_multiline_labels():
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["Q1\n2026", "Q2\n2026"]
    data.add_series("Sales\nUSD", [10, 20])
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(5), Inches(4), data
    )

    (table,) = partition_pptx(file=BytesIO(save(presentation)), languages=["eng"])

    assert isinstance(table, Table)
    assert table.text == "Category Sales USD\n\nQ1 2026 10\n\nQ2 2026 20"
