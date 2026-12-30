import csv
from io import BytesIO, StringIO

import pandas as pd
import pytest

from unstructured.partition.csv import partition_csv
from unstructured.partition.tsv import partition_tsv


@pytest.mark.parametrize(
    ("partitioner", "delimiter"), [(partition_csv, ","), (partition_tsv, "\t")]
)
@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize(
    "rows",
    [
        [["name", "amount"], ["Ada", "001"], ["Bo", "N/A"]],
        [["", "name", "name", "name.1"], ["", "A", "B", "C"]],
        [["head\nline", "head\twith\ttab"], ["a\nb", " c\t d "]],
        [["name", "value"], ["<b>literal</b>", "&nbsp; & < > \" '"], ["東京", "emoji 🛰️"]],
        [["a", "b", "c"], ["a", "b"], ["", "", ""]],
        [["name", "value"], ["alpha", "a\x00b"], ["beta", "\x0b\x0cvalue"]],
        [["head", "only"]],
        [],
    ],
)
def test_disabling_html_preserves_text_and_all_other_serialized_fields(
    partitioner, delimiter, include_header, rows
):
    with StringIO(newline="") as buffer:
        csv.writer(buffer, delimiter=delimiter).writerows(rows)
        payload = buffer.getvalue().encode("utf-8")
    kwargs = {"include_header": include_header, "languages": ["eng"]}

    with_html = partitioner(file=BytesIO(payload), infer_table_structure=True, **kwargs)
    without_html = partitioner(file=BytesIO(payload), infer_table_structure=False, **kwargs)

    expected = [element.to_dict() for element in with_html]
    for element in expected:
        element["metadata"].pop("text_as_html", None)
    assert [element.to_dict() for element in without_html] == expected
    assert all(element.metadata.text_as_html is None for element in without_html)


@pytest.mark.parametrize(
    ("partitioner", "delimiter"), [(partition_csv, ","), (partition_tsv, "\t")]
)
@pytest.mark.parametrize("include_header", [False, True])
def test_text_only_output_does_not_render_body_rows_as_html(
    partitioner, delimiter, include_header, monkeypatch
):
    payload = delimiter.join(["name", "amount"]) + "\n"
    payload += delimiter.join(["Ada", "001"]) + "\n"
    payload += delimiter.join(["Bo", "002"]) + "\n"
    rendered_row_counts = []
    original_to_html = pd.DataFrame.to_html

    def record_html_render(dataframe, *args, **kwargs):
        rendered_row_counts.append(len(dataframe))
        return original_to_html(dataframe, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_html", record_html_render)

    elements = partitioner(
        file=BytesIO(payload.encode()),
        include_header=include_header,
        infer_table_structure=False,
        languages=["eng"],
    )

    assert len(elements) == 1
    assert elements[0].text == "name amount\n\nAda 001\n\nBo 002"
    assert elements[0].metadata.text_as_html is None
    assert not any(rendered_row_counts)


@pytest.mark.parametrize(
    ("partitioner", "delimiter"), [(partition_csv, ","), (partition_tsv, "\t")]
)
@pytest.mark.parametrize("include_header", [False, True])
@pytest.mark.parametrize("control", ["\x01", "\x0b", "\x0c", "\x16"])
def test_xml_incompatible_characters_match_the_existing_renderer(
    partitioner, delimiter, include_header, control
):
    payload = f"name{delimiter}value\nfirst{delimiter}a{control}b\n".encode()
    rendered, plain = [
        partitioner(
            file=BytesIO(payload),
            include_header=include_header,
            infer_table_structure=flag,
            languages=["eng"],
        )[0]
        for flag in (True, False)
    ]
    assert plain.text == rendered.text
    assert plain.id == rendered.id
    assert plain.metadata.text_as_html is None
    assert rendered.metadata.text_as_html is not None


@pytest.mark.parametrize("payload", [b"name\nab\x00cd\nx\n", b"\x00name\nx\ny\n"])
@pytest.mark.parametrize("include_header", [False, True])
def test_single_column_nul_uses_installed_renderer(payload, include_header):
    rendered, plain = [
        partition_csv(
            file=BytesIO(payload),
            include_header=include_header,
            infer_table_structure=flag,
            languages=["eng"],
        )[0]
        for flag in (True, False)
    ]
    assert plain.text == rendered.text
    assert plain.id == rendered.id
