"""XY-cut returns the same order for tied boxes whatever sort numpy picks (#4919)."""

import os
import subprocess
import sys

import numpy as np
import pytest

from unstructured.partition.utils import xycut

# One column of 24 overlapping boxes whose top edges repeat 0, 1, 2 (from #4919).
TIED_BOXES = [[10, i % 3, 60, 100] for i in range(24)]

CUTS = [xycut.recursive_xy_cut, xycut.recursive_xy_cut_swapped]


def _order(cut, boxes):
    res = []
    cut(np.array(boxes), np.arange(len(boxes)), res)
    return [int(i) for i in res]


@pytest.mark.parametrize("cut", CUTS)
def test_tied_boxes_keep_their_input_order(cut):
    # A stable sort leaves boxes with equal coordinates in the order they were given.
    order = _order(cut, TIED_BOXES)
    for top in range(3):
        group = [i for i in order if TIED_BOXES[i][1] == top]
        assert group == sorted(group)


def test_both_xy_cut_variants_agree_on_tied_boxes():
    assert _order(xycut.recursive_xy_cut, TIED_BOXES) == _order(
        xycut.recursive_xy_cut_swapped, TIED_BOXES
    )


_CHILD = """
import numpy as np
from unstructured.partition.utils import xycut

boxes = np.array({boxes!r})
for cut in (xycut.recursive_xy_cut, xycut.recursive_xy_cut_swapped):
    res = []
    cut(boxes, np.arange(len(boxes)), res)
    print([int(i) for i in res])
"""


def _child_orders(disable_simd: bool):
    env = dict(os.environ)
    if disable_simd:
        env["NPY_DISABLE_CPU_FEATURES"] = "X86_V3,X86_V4,AVX512_ICL,AVX512_SPR"
    else:
        env.pop("NPY_DISABLE_CPU_FEATURES", None)
    out = subprocess.run(
        [sys.executable, "-c", _CHILD.format(boxes=TIED_BOXES)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip().splitlines()


def test_order_does_not_depend_on_numpy_cpu_dispatch():
    # numpy chooses its argsort implementation per CPU; on x86 the baseline and SIMD
    # versions order equal keys differently unless the sort is stable.
    assert _child_orders(disable_simd=False) == _child_orders(disable_simd=True)
