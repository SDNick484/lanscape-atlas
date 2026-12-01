/* lanscape-atlas: shared geometry (plain ES2017, no libraries, no build step).
 *
 * The one JavaScript copy of the plan geometry; the Python copy is
 * lanscape_atlas/floorplan/geometry.py. Both are checked against the same vectors in
 * tests/fixtures/geometry_vectors.json (tests/test_geometry.py and
 * tests/browser/test_geometry_vectors_browser.py), so they cannot drift apart silently.
 *
 * Coordinates are normalized to [0, 1]. Angles and lengths are measured in
 * aspect-corrected space, (x, y * aspect) with aspect = plan height / width.
 *
 * Loaded with `defer` before floorplan.js and floorplan-draw*.js; exposes Atlas.geometry.
 */
(function () {
  "use strict";

  var Atlas = (window.Atlas = window.Atlas || {});
  var MAX_POINTS = 500; // per wall (server: WALL_MAX_POINTS)
  var MIN_SIDE = 0.002; // smallest furniture side, as a fraction of the plan width
  var FIT_TOL = 1e-6; // a corner may overshoot the plan by this much (server: 2e-6)
  var EPS = 1e-12; // same as lanscape_atlas.floorplan.geometry._EPS
  var SIGNS = [[-1, -1], [1, -1], [1, 1], [-1, 1]]; // rectangle corners, in order

  function round6(v) { return Math.round(v * 1e6) / 1e6; }
  function round4(v) { return Math.round(v * 1e4) / 1e4; }
  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }
  function clamp01(v) { return clamp(v, 0, 1); }
  function roundPt(p) { return [round6(clamp01(p[0])), round6(clamp01(p[1]))]; }
  function copy(o) { return JSON.parse(JSON.stringify(o)); }
  function dist(a, b) { return Math.hypot(a[0] - b[0], a[1] - b[1]); }

  // Distance from point p to segment a-b (any one 2-D space).
  function segDist(p, a, b) {
    var dx = b[0] - a[0], dy = b[1] - a[1];
    var len2 = dx * dx + dy * dy;
    var t = len2 > 0 ? clamp(((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len2, 0, 1) : 0;
    return Math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy));
  }


  // ------------------------------------------------------------- pure geometry

  // Direction of (dx, dy) in degrees, aspect-corrected (90 looks square on any plan).
  function angleDeg(dx, dy, aspect) {
    return Math.atan2(dy * aspect, dx) * 180 / Math.PI;
  }

  var D = Math.SQRT1_2;
  var DIRS = [[1, 0], [D, D], [0, 1], [-D, D], [-1, 0], [-D, -D], [0, -1], [D, -D]];

  // Shift lock: `to` moved onto the nearest 0/45/90-degree line through `from`
  // (aspect-corrected), as the projection onto that line, shortened if needed to stay
  // on the plan. Horizontal and vertical results copy from's y or x exactly.
  function lockAngle(from, to, aspect) {
    var dx = to[0] - from[0], dy = (to[1] - from[1]) * aspect;
    if (dx === 0 && dy === 0) {
      return [from[0], from[1]];
    }
    var k = Math.round(Math.atan2(dy, dx) / (Math.PI / 4));
    var u = DIRS[((k % 8) + 8) % 8];
    var len = dx * u[0] + dy * u[1];
    var lim = Infinity;
    if (u[0] > 0) { lim = Math.min(lim, (1 - from[0]) / u[0]); }
    if (u[0] < 0) { lim = Math.min(lim, -from[0] / u[0]); }
    if (u[1] > 0) { lim = Math.min(lim, (1 - from[1]) * aspect / u[1]); }
    if (u[1] < 0) { lim = Math.min(lim, -from[1] * aspect / u[1]); }
    len = Math.max(0, Math.min(len, lim));
    return [
      u[0] === 0 ? from[0] : from[0] + u[0] * len,
      u[1] === 0 ? from[1] : from[1] + u[1] * len / aspect,
    ];
  }

  // Real length in mm between normalized points (cf. floorplan/geometry.plan_length_mm).
  function lengthMm(a, b, widthMm, aspect) {
    return Math.hypot((b[0] - a[0]) * widthMm, (b[1] - a[1]) * widthMm * aspect);
  }

  // The point exactly `mm` from `from` toward `toward`, or null without a direction.
  function pointAtLength(from, toward, mm, widthMm, aspect) {
    var dx = toward[0] - from[0], dy = (toward[1] - from[1]) * aspect;
    var n = Math.hypot(dx, dy);
    if (!(n > 1e-12)) {
      return null;
    }
    var l = mm / widthMm;
    return [from[0] + dx / n * l, from[1] + dy / n * l / aspect];
  }

  // Wall rules the server enforces (floorplan/geometry.parse_wall), for edits in place.
  function wallOk(g) {
    var pts = g.points, n = pts.length, i;
    if (n < 2 || n > MAX_POINTS || (g.closed && n < 3)) {
      return false;
    }
    for (i = 0; i + 1 < n; i += 1) {
      if (pts[i][0] === pts[i + 1][0] && pts[i][1] === pts[i + 1][1]) { return false; }
    }
    return !(g.closed && pts[n - 1][0] === pts[0][0] && pts[n - 1][1] === pts[0][1]);
  }

  // The four normalized corners of furniture rect r on a plan of aspect A (height /
  // width); the rectangle turns in aspect-corrected space (cf. geometry.rect_corners).
  function rectCorners(r, A) {
    var a = r.angle * Math.PI / 180, ux = Math.cos(a), uy = Math.sin(a);
    var cx = r.cx, cy = r.cy * A;
    return SIGNS.map(function (sg) {
      var dx = sg[0] * r.w / 2, dy = sg[1] * r.h / 2;
      return [cx + dx * ux - dy * uy, (cy + dx * uy + dy * ux) / A];
    });
  }

  function rectFits(r, A) {
    return r.w > 0 && r.h > 0 && rectCorners(r, A).every(function (c) {
      return c[0] >= -FIT_TOL && c[0] <= 1 + FIT_TOL && c[1] >= -FIT_TOL && c[1] <= 1 + FIT_TOL;
    });
  }

  function roundRect(r) {
    return { cx: round6(r.cx), cy: round6(r.cy), w: round6(r.w), h: round6(r.h), angle: round4(r.angle) };
  }

  // The rectangle between t = 0 (orig, which fits) and t = 1 (make(1)) that goes
  // furthest while still fitting the plan: t = 1 if it fits, else the largest t found
  // by bisection. make(t) returns an unrounded rect.
  function furthestFit(make, A) {
    var full = roundRect(make(1));
    if (rectFits(full, A)) { return full; }
    var lo = 0, hi = 1, i;
    for (i = 0; i < 16; i += 1) {
      var mid = (lo + hi) / 2;
      if (rectFits(roundRect(make(mid)), A)) { lo = mid; } else { hi = mid; }
    }
    return roundRect(make(lo));
  }

  // Resize: corner i goes toward plan point q, the opposite corner stays put.
  function resizeRect(o, i, q, A) {
    var a = o.angle * Math.PI / 180, ux = Math.cos(a), uy = Math.sin(a);
    var sg = SIGNS[i];
    var opp = [
      o.cx - sg[0] * o.w / 2 * ux + sg[1] * o.h / 2 * uy,
      o.cy * A - sg[0] * o.w / 2 * uy - sg[1] * o.h / 2 * ux,
    ];
    var dx = q[0] - opp[0], dy = q[1] * A - opp[1];
    var lx = Math.max(MIN_SIDE, sg[0] * (dx * ux + dy * uy));
    var ly = Math.max(MIN_SIDE, sg[1] * (-dx * uy + dy * ux));
    return furthestFit(function (t) {
      var w = o.w + (lx - o.w) * t, h = o.h + (ly - o.h) * t;
      var cx = opp[0] + sg[0] * w / 2 * ux - sg[1] * h / 2 * uy;
      var cy = opp[1] + sg[0] * w / 2 * uy + sg[1] * h / 2 * ux;
      return { cx: cx, cy: cy / A, w: w, h: h, angle: o.angle };
    }, A);
  }

  // Rotate: the rotate handle (above the top edge) turns toward plan point q; step > 0
  // rounds the angle to that many degrees.
  function rotateRect(o, q, A, step) {
    var target = Math.atan2(q[1] * A - o.cy * A, q[0] - o.cx) * 180 / Math.PI + 90;
    if (step > 0) { target = Math.round(target / step) * step; }
    var delta = ((target - o.angle) % 360 + 540) % 360 - 180; // the short way round
    return furthestFit(function (t) {
      var ang = ((o.angle + delta * t + 180) % 360 + 360) % 360 - 180;
      return { cx: o.cx, cy: o.cy, w: o.w, h: o.h, angle: ang };
    }, A);
  }

  // Furniture outline rules the server enforces (geometry.parse_furniture).
  function outlineOk(g) {
    var pts = g.points, n = pts.length, i;
    if (n < 3 || n > MAX_POINTS) { return false; }
    for (i = 0; i < n; i += 1) {
      var b = pts[(i + 1) % n];
      if (pts[i][0] === b[0] && pts[i][1] === b[1]) { return false; }
    }
    return true;
  }

  function onSegment(x, y, a, b) {
    var cross = (b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0]);
    if (Math.abs(cross) > EPS) {
      return false;
    }
    return (
      Math.min(a[0], b[0]) - EPS <= x && x <= Math.max(a[0], b[0]) + EPS &&
      Math.min(a[1], b[1]) - EPS <= y && y <= Math.max(a[1], b[1]) + EPS
    );
  }

  // Even-odd ray cast; points on an edge or vertex count as inside (as
  // geometry.point_in_polygon).
  function pointInPolygon(x, y, poly) {
    var n = poly.length;
    var i;
    for (i = 0; i < n; i += 1) {
      if (onSegment(x, y, poly[i], poly[(i + 1) % n])) {
        return true;
      }
    }
    var inside = false;
    var j = n - 1;
    for (i = 0; i < n; i += 1) {
      var xi = poly[i][0], yi = poly[i][1], xj = poly[j][0], yj = poly[j][1];
      if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) {
        inside = !inside;
      }
      j = i;
    }
    return inside;
  }

  function segsCross(a, b, c, d) {
    function orient(p, q, r) { return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]); }
    function on(p, a2, b2) {
      return Math.min(a2[0], b2[0]) - 1e-12 <= p[0] && p[0] <= Math.max(a2[0], b2[0]) + 1e-12 &&
        Math.min(a2[1], b2[1]) - 1e-12 <= p[1] && p[1] <= Math.max(a2[1], b2[1]) + 1e-12;
    }
    var E = 1e-12;
    var d1 = orient(c, d, a), d2 = orient(c, d, b), d3 = orient(a, b, c), d4 = orient(a, b, d);
    if (((d1 > E && d2 < -E) || (d1 < -E && d2 > E)) && ((d3 > E && d4 < -E) || (d3 < -E && d4 > E))) {
      return true;
    }
    return (Math.abs(d1) <= E && on(a, c, d)) || (Math.abs(d2) <= E && on(b, c, d)) ||
      (Math.abs(d3) <= E && on(c, a, b)) || (Math.abs(d4) <= E && on(d, a, b));
  }

  function polygonIsSimple(pts) {
    var n = pts.length, i, j;
    for (i = 0; i < n; i += 1) {
      for (j = i + 1; j < n; j += 1) {
        if (j === i + 1 || (i === 0 && j === n - 1)) { continue; }
        if (segsCross(pts[i], pts[(i + 1) % n], pts[j], pts[(j + 1) % n])) { return false; }
      }
    }
    return true;
  }

  // Area in mm2 of a normalized polygon (cf. geometry.polygon_area_mm2): shoelace in
  // aspect-corrected units times widthMm squared, never negative; null for a polygon
  // whose edges cross itself (it has no meaningful area).
  function polygonAreaMm2(pts, aspect, widthMm) {
    if (pts.length < 3 || !(widthMm > 0) || !polygonIsSimple(pts)) {
      return null;
    }
    var twice = 0, i;
    for (i = 0; i < pts.length; i += 1) {
      var a = pts[i], b = pts[(i + 1) % pts.length];
      twice += a[0] * b[1] * aspect - b[0] * a[1] * aspect;
    }
    return Math.abs(twice) / 2 * widthMm * widthMm;
  }

  function segments(g) {
    var out = [], pts = g.points, i;
    for (i = 0; i + 1 < pts.length; i += 1) { out.push([pts[i], pts[i + 1]]); }
    if (g.closed && pts.length > 2) { out.push([pts[pts.length - 1], pts[0]]); }
    return out;
  }

  Atlas.geometry = {
    round6: round6,
    round4: round4,
    clamp: clamp,
    clamp01: clamp01,
    roundPt: roundPt,
    copy: copy,
    dist: dist,
    segDist: segDist,
    segments: segments,
    angleDeg: angleDeg,
    lockAngle: lockAngle,
    lengthMm: lengthMm,
    pointAtLength: pointAtLength,
    wallOk: wallOk,
    rectCorners: rectCorners,
    rectFits: rectFits,
    resizeRect: resizeRect,
    rotateRect: rotateRect,
    outlineOk: outlineOk,
    pointInPolygon: pointInPolygon,
    polygonIsSimple: polygonIsSimple,
    polygonAreaMm2: polygonAreaMm2,
  };
})();
