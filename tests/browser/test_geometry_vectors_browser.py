"""The JavaScript geometry (static/atlas-geometry.js) against the shared test vectors.

tests/fixtures/geometry_vectors.json is also read by tests/test_geometry.py, which runs
the Python geometry (floorplan/geometry.py) through the same cases: if either copy
changes an answer, one of the two tests fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")

VECTORS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "geometry_vectors.json").read_text()
)

# Runs every vector through Atlas.geometry and returns {section: [the answers, in order]}.
RUN = """(v) => {
  const g = window.Atlas.geometry;
  const pts = (raw) => Array.isArray(raw)
    ? raw : Array.from({length: raw.line}, (_, i) => [i / 1000, 0.5]);
  return {
    point_in_polygon: v.point_in_polygon.map(
      c => g.pointInPolygon(c.point[0], c.point[1], c.polygon)),
    plan_length_mm: v.plan_length_mm.map(
      c => g.lengthMm([0, 0], [c.dx, c.dy], c.width_mm, c.height / c.width)),
    rect_corners: v.rect_corners.map(c => g.rectCorners(c.rect, c.aspect)),
    rect_fits: v.rect_fits.map(c => g.rectFits(c.rect, c.height / c.width)),
    polygon_is_simple: v.polygon_is_simple.map(c => g.polygonIsSimple(c.points)),
    polygon_area_mm2: v.polygon_area_mm2.map(
      c => g.polygonAreaMm2(c.points, c.height / c.width, c.width_mm)),
    wall: v.wall.map(c => g.wallOk({...c.geometry, points: pts(c.geometry.points)})),
    outline: v.outline.map(c => g.outlineOk({points: pts(c.points)})),
  };
}"""


def test_js_geometry_gives_the_shared_vectors_answers(page: Any, live_server: str) -> None:
    page.goto(f"{live_server}/floorplan")
    got = page.evaluate(RUN, VECTORS)
    assert got["point_in_polygon"] == [v["inside"] for v in VECTORS["point_in_polygon"]]
    assert got["rect_fits"] == [v["fits"] for v in VECTORS["rect_fits"]]
    assert got["polygon_is_simple"] == [v["simple"] for v in VECTORS["polygon_is_simple"]]
    assert got["wall"] == [v["valid"] for v in VECTORS["wall"]]
    assert got["outline"] == [v["valid"] for v in VECTORS["outline"]]
    assert got["plan_length_mm"] == pytest.approx([v["mm"] for v in VECTORS["plan_length_mm"]])
    for mine, want in zip(got["rect_corners"], VECTORS["rect_corners"], strict=True):
        assert [c for corner in mine for c in corner] == pytest.approx(
            [c for corner in want["corners"] for c in corner], abs=1e-9
        )
    for mine, want in zip(got["polygon_area_mm2"], VECTORS["polygon_area_mm2"], strict=True):
        if want["area_mm2"] is None:
            assert mine is None
        else:
            assert mine == pytest.approx(want["area_mm2"], rel=1e-9)
