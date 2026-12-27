"""Per-class reports from object detection dumps."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest

from unstructured.metrics.evaluate import ObjectDetectionPerClassMetricsCalculator


@pytest.mark.parametrize(
    ("detected", "missed"),
    [("section_header", "section_header"), ("Text", "Title")],
)
def test_per_class_report_keeps_documents(tmp_path: Path, detected: str, missed: str) -> None:
    """Keep underscored labels and distinguish a missed detection from an absent class."""
    labels = tmp_path / "labels"
    labels.mkdir()
    for stem, label in [("hit", detected), ("miss", missed)]:
        dump = tmp_path / "analysis" / stem / "layout_dump"
        dump.mkdir(parents=True)
        page = {
            "number": 1,
            "size": {"width": 50, "height": 50},
            "elements": [{"type": label, "bbox": [5, 5, 25, 25], "prob": 0.9}],
        }
        data = {"object_detection_classes": [label], "pages": [page]}
        (labels / f"{stem}.pdf.json").write_text(json.dumps(data), encoding="utf-8")
        if stem == "miss":
            page["elements"] = []
        (dump / "object_detection.json").write_text(json.dumps(data), encoding="utf-8")

    calculator = ObjectDetectionPerClassMetricsCalculator(tmp_path, labels)
    report = calculator.calculate(
        executor=ThreadPoolExecutor(max_workers=1),
        export_dir=tmp_path,
        visualize_progress=False,
        display_agg_df=False,
    ).set_index("filename")
    aggregate = pd.read_csv(
        tmp_path / calculator.default_agg_tsv_name, sep="\t", index_col="metric"
    )

    assert set(report.index) == {"hit.pdf", "miss.pdf"}
    for metric in ("f1_score", "m_ap", "precision", "recall"):
        hit_column = f"{metric}_{detected}"
        miss_column = f"{metric}_{missed}"
        assert report.loc["hit.pdf", hit_column] == pytest.approx(1)
        assert report.loc["miss.pdf", miss_column] == pytest.approx(0)
        if detected == missed:
            assert aggregate.loc[hit_column, "average"] == pytest.approx(0.5)
            assert aggregate.loc[hit_column, "count"] == 2
        else:
            assert pd.isna(report.loc["hit.pdf", miss_column])
            assert pd.isna(report.loc["miss.pdf", hit_column])
            assert aggregate.loc[hit_column, "average"] == pytest.approx(1)
            assert aggregate.loc[hit_column, "count"] == 1
