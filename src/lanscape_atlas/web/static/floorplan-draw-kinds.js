/* lanscape-atlas floor plan page, Draw mode: the shape kinds (wall, door, furniture,
 * label). Plain ES2017, no libraries, no build step. Loaded with `defer` after
 * atlas-geometry.js and before floorplan-draw.js, which calls LanscapeFP.drawKinds(S)
 * once per drawing session.
 *
 * Shape kinds (KINDS) say how each kind draws, is hit, moves and shows handles; the
 * tools that make them are in floorplan-draw-tools.js. A kind may draw into the text
 * layer (`layer: "texts"`, above room labels, below markers) instead of the shape layer
 * (furniture, walls, doors, below rooms). `dependents` names the kinds whose drawing
 * depends on this kind's shapes (a door cuts a gap in the wall it sits on), so a drag
 * can redraw just them.
 *
 * S is the session object floorplan-draw.js builds: the plan, the view, the shapes and
 * the helpers every draw module shares. This file adds S.KINDS and S.byZ.
 */
(function () {
  "use strict";

  var FP = (window.LanscapeFP = window.LanscapeFP || {});
  var G = window.Atlas.geometry;
  var ROT_PX = 24; // the rotate handle sits this far (screen px) outside the top edge
  var DOOR_MIN = 0.002; // narrowest door, as a fraction of the plan width

  FP.drawKinds = function (S) {
    var ctx = S.ctx;
    var plan = S.plan;
    var view = S.view;
    var W = S.W;
    var H = S.H;
    var A = S.A;
    var widthMm = S.widthMm;
    var mods = S.mods;
    var svgEl = S.svgEl;
    var px = S.px;
    var fromPx = S.fromPx;
    var client = S.client;
    var f2 = S.f2;
    var fmt = S.fmt;
    var live = S.live;
    var lengthsOn = S.lengthsOn;
    var round6 = G.round6;
    var clamp = G.clamp;
    var clamp01 = G.clamp01;
    var roundPt = G.roundPt;
    var copy = G.copy;
    var dist = G.dist;
    var segDist = G.segDist;
    var segments = G.segments;
    var lockAngle = G.lockAngle;
    var lengthMm = G.lengthMm;
    var wallOk = G.wallOk;
    var rectCorners = G.rectCorners;
    var rectFits = G.rectFits;
    var resizeRect = G.resizeRect;
    var rotateRect = G.rotateRect;
    var outlineOk = G.outlineOk;
    var pointInPolygon = G.pointInPolygon;

    function wallPath(s) {
      // Gaps where doors sit on the wall's line: [t0, t1] per segment, along it.
      var doors = live().filter(function (d) { return d.kind === "door"; });
      var tol = Math.max(W, H) / 2000;
      var d = [], penOn = false;
      segments(s.geometry).forEach(function (seg) {
        var P = px(seg[0]), Q = px(seg[1]);
        var len = dist(P, Q);
        var ux = (Q[0] - P[0]) / len, uy = (Q[1] - P[1]) / len;
        var gaps = [];
        doors.forEach(function (door) {
          var g = door.geometry, a = g.angle * Math.PI / 180;
          var c = px([g.x, g.y]);
          var cross = Math.abs(Math.cos(a) * uy - Math.sin(a) * ux);
          var off = Math.abs((c[0] - P[0]) * uy - (c[1] - P[1]) * ux);
          if (cross < 1e-3 && off < tol) {
            var tc = ((c[0] - P[0]) * ux + (c[1] - P[1]) * uy) / len, half = g.width * W / 2 / len;
            if (tc + half > 0 && tc - half < 1) { gaps.push([Math.max(0, tc - half), Math.min(1, tc + half)]); }
          }
        });
        gaps.sort(function (x, y) { return x[0] - y[0]; });
        var pieces = [], t = 0;
        gaps.forEach(function (gp) {
          if (gp[0] > t) { pieces.push([t, gp[0]]); }
          t = Math.max(t, gp[1]);
        });
        if (t < 1) { pieces.push([t, 1]); }
        pieces.forEach(function (pc) {
          var a = [P[0] + (Q[0] - P[0]) * pc[0], P[1] + (Q[1] - P[1]) * pc[0]];
          var b = [P[0] + (Q[0] - P[0]) * pc[1], P[1] + (Q[1] - P[1]) * pc[1]];
          d.push((penOn && pc[0] === 0 ? "L" : "M" + f2(a[0]) + " " + f2(a[1]) + " L") + f2(b[0]) + " " + f2(b[1]));
          penOn = pc[1] === 1;
        });
        if (!pieces.length) { penOn = false; }
      });
      // An unbroken closed wall: close the path so its first corner is joined too.
      if (s.geometry.closed && d.length && penOn && d.join(" ").split("M").length === 2) {
        d.push("Z");
      }
      return d.join(" ");
    }

    // A door's points in plan pixels: centre c, direction u, opening ends a and b,
    // hinge, leaf end and the far end of the opening (where the swing arc lands).
    function doorParts(g) {
      var ang = g.angle * Math.PI / 180;
      var u = [Math.cos(ang), Math.sin(ang)];
      var c = px([g.x, g.y]);
      var w = g.width * W;
      var a = [c[0] - u[0] * w / 2, c[1] - u[1] * w / 2];
      var b = [c[0] + u[0] * w / 2, c[1] + u[1] * w / 2];
      var hinge = g.flip & 2 ? b : a, far = g.flip & 2 ? a : b;
      var side = g.flip & 1 ? -1 : 1;
      var leaf = [hinge[0] - u[1] * w * side, hinge[1] + u[0] * w * side];
      return { c: c, u: u, w: w, a: a, b: b, hinge: hinge, far: far, leaf: leaf };
    }

    function doorPath(g) {
      var p = doorParts(g);
      var v1 = [p.leaf[0] - p.hinge[0], p.leaf[1] - p.hinge[1]];
      var v2 = [p.far[0] - p.hinge[0], p.far[1] - p.hinge[1]];
      var sweep = v1[0] * v2[1] - v1[1] * v2[0] > 0 ? 1 : 0;
      return "M" + f2(p.hinge[0]) + " " + f2(p.hinge[1]) + " L" + f2(p.leaf[0]) + " " + f2(p.leaf[1]) +
        " A" + f2(p.w) + " " + f2(p.w) + " 0 0 " + sweep + " " + f2(p.far[0]) + " " + f2(p.far[1]);
    }

    function shapeClass(s, cls) {
      return cls + (s.id === S.selectedId ? " selected" : "") + (s.id < 0 || S.updated[s.id] ? " unsaved" : "");
    }

    // Translate geometry g by plan delta d, clamped so every point stays on the plan.
    function moveBy(pts, d) {
      var lo = [-Infinity, -Infinity], hi = [Infinity, Infinity];
      pts.forEach(function (q) {
        [0, 1].forEach(function (i) {
          lo[i] = Math.max(lo[i], -q[i]);
          hi[i] = Math.min(hi[i], 1 - q[i]);
        });
      });
      return [clamp(d[0], lo[0], hi[0]), clamp(d[1], lo[1], hi[1])];
    }

    // Per kind: z (drawn in ascending z; on a tie under the pointer the higher z is
    // picked), draw(shape) -> SVG element, hit(geometry, client) -> screen px distance,
    // handles(geometry) -> client points, dragHandle(shape, index, plan point),
    // move(geometry, original, plan delta), valid(geometry); optional corners(geometry)
    // (snap targets), lengths(shape, group) (measurement labels), layer ("texts" draws
    // into the text layer), dependents (kinds whose drawing depends on this kind's
    // shapes) and invalid (the message when an edit leaves it invalid).
    // hit() also gets the shape, for kinds whose size depends on its text.
    var KINDS = {
      wall: {
        z: 1,
        draw: function (s) {
          return svgEl("path", { "class": shapeClass(s, "fp-wall"), "data-shape-id": s.id, d: wallPath(s) });
        },
        hit: function (g, c) {
          var best = Infinity;
          segments(g).forEach(function (seg) { best = Math.min(best, segDist(c, client(seg[0]), client(seg[1]))); });
          return best;
        },
        corners: function (g) { return g.points; },
        handles: function (g) { return g.points.map(function (q) { return client(q); }); },
        dragHandle: function (s, i, raw) {
          var pts = s.geometry.points;
          var prev = i > 0 ? pts[i - 1] : s.geometry.closed ? pts[pts.length - 1] : pts[1];
          var p = [clamp01(raw[0]), clamp01(raw[1])];
          p = mods.shift ? lockAngle(prev, p, A) : S.snap(p, { rooms: true, grid: true, skip: { id: s.id, index: i } }).p;
          pts[i] = roundPt(p);
        },
        move: function (g, o, d) {
          d = moveBy(o.points, d);
          g.points = o.points.map(function (q) { return roundPt([q[0] + d[0], q[1] + d[1]]); });
        },
        valid: wallOk,
        lengths: function (s, g) {
          segments(s.geometry).forEach(function (seg, i) {
            var m = px([(seg[0][0] + seg[1][0]) / 2, (seg[0][1] + seg[1][1]) / 2]);
            var t = svgEl("text", {
              "class": "fp-length",
              "data-shape-id": s.id,
              "data-segment": i,
              x: f2(m[0]),
              y: f2(m[1]),
              "font-size": ctx.size(1.3),
            });
            t.textContent = fmt(lengthMm(seg[0], seg[1], widthMm, A));
            g.appendChild(t);
          });
        },
      },
      door: {
        z: 2,
        dependents: ["wall"], // a door cuts a gap in the wall it sits on
        draw: function (s) {
          var g = svgEl("g", { "class": shapeClass(s, "fp-door"), "data-shape-id": s.id });
          g.appendChild(svgEl("path", { "class": "fp-door-swing", d: doorPath(s.geometry) }));
          return g;
        },
        hit: function (g, c) {
          var p = doorParts(g);
          function cl(q) { return client(fromPx(q)); }
          return Math.min(segDist(c, cl(p.a), cl(p.b)), segDist(c, cl(p.hinge), cl(p.leaf)));
        },
        handles: function (g) {
          var p = doorParts(g);
          return [client(fromPx(p.a)), client(fromPx(p.b))];
        },
        dragHandle: function (s, i, raw) {
          var p = doorParts(s.geometry), q = px(raw);
          var half = Math.abs((q[0] - p.c[0]) * p.u[0] + (q[1] - p.c[1]) * p.u[1]);
          s.geometry.width = round6(clamp(2 * half / W, DOOR_MIN, 1));
        },
        move: function (g, o, d) {
          d = moveBy([[o.x, o.y]], d);
          g.x = round6(clamp01(o.x + d[0]));
          g.y = round6(clamp01(o.y + d[1]));
        },
        valid: function () { return true; },
      },
      furniture: {
        z: 0,
        draw: function (s) {
          var g = svgEl("g", { "class": shapeClass(s, "fp-furniture"), "data-shape-id": s.id });
          var pts = furnitureOutline(s.geometry);
          g.appendChild(svgEl("polygon", { "class": "fp-furniture-body", points: pts.map(function (p) { var q = px(p); return f2(q[0]) + "," + f2(q[1]); }).join(" ") }));
          if (s.label) {
            var c = centroid(pts), q = px(c);
            var t = svgEl("text", { "class": "fp-furniture-name", x: f2(q[0]), y: f2(q[1]), "font-size": ctx.size(1.3) });
            if (dimsShown(s)) { t.setAttribute("dy", ctx.size(-0.8)); }
            t.textContent = s.label;
            g.appendChild(t);
          }
          return g;
        },
        hit: function (g, c) {
          var pts = furnitureOutline(g).map(client);
          if (pointInPolygon(c[0], c[1], pts)) { return 0; }
          var best = Infinity, i;
          for (i = 0; i < pts.length; i += 1) { best = Math.min(best, segDist(c, pts[i], pts[(i + 1) % pts.length])); }
          return best;
        },
        handles: function (g) {
          if (!g.rect) { return g.points.map(function (q) { return client(q); }); }
          var cs = rectCorners(g.rect, A).map(function (q) { return client(q); });
          var mid = [(cs[0][0] + cs[1][0]) / 2, (cs[0][1] + cs[1][1]) / 2];
          var ctr = client([g.rect.cx, g.rect.cy]);
          var dx = mid[0] - ctr[0], dy = mid[1] - ctr[1], n = Math.hypot(dx, dy) || 1;
          return cs.concat([[mid[0] + dx / n * ROT_PX, mid[1] + dy / n * ROT_PX]]);
        },
        dragHandle: function (s, i, raw) {
          var g = s.geometry;
          if (g.points) {
            var p = [clamp01(raw[0]), clamp01(raw[1])];
            g.points[i] = roundPt(mods.shift ? p : S.snap(p, { rooms: true, grid: true }).p);
          } else if (i === 4) {
            g.rect = rotateRect(g.rect, raw, A, mods.shift ? 15 : 0);
          } else {
            g.rect = resizeRect(g.rect, i, [clamp01(raw[0]), clamp01(raw[1])], A);
          }
        },
        move: function (g, o, d) {
          if (o.rect) {
            d = moveBy(rectCorners(o.rect, A), d);
            g.rect = copy(o.rect);
            g.rect.cx = round6(o.rect.cx + d[0]);
            g.rect.cy = round6(o.rect.cy + d[1]);
          } else {
            d = moveBy(o.points, d);
            g.points = o.points.map(function (q) { return roundPt([q[0] + d[0], q[1] + d[1]]); });
          }
        },
        valid: function (g) { return g.rect ? rectFits(g.rect, A) : outlineOk(g); },
        invalid: "Two corners of an outline can't be on the same point: moved back.",
        lengths: function (s, g) {
          if (!s.geometry.rect) { return; }
          var r = s.geometry.rect, q = px([r.cx, r.cy]);
          var t = svgEl("text", { "class": "fp-length fp-furniture-dims", "data-shape-id": s.id, x: f2(q[0]), y: f2(q[1]), "font-size": ctx.size(1.2) });
          if (s.label) { t.setAttribute("dy", ctx.size(0.8)); }
          t.textContent = fmt(r.w * widthMm) + " \u00d7 " + fmt(r.h * widthMm);
          g.appendChild(t);
        },
      },
      label: {
        z: 3,
        layer: "texts",
        draw: function (s) {
          var q = px([s.geometry.x, s.geometry.y]);
          var t = svgEl("text", { "class": shapeClass(s, "fp-label"), "data-shape-id": s.id, x: f2(q[0]), y: f2(q[1]), "font-size": labelFont(s.geometry) });
          t.textContent = s.label || "";
          return t;
        },
        hit: function (g, c, s) {
          var ctr = client([g.x, g.y]);
          var px1 = dist(client([0, 0]), client([1 / W, 0])); // screen px per plan px
          var fs = g.size * W / view.zoom() * px1;
          var hw = Math.max(1, (s && s.label ? s.label.length : 1)) * fs * 0.3, hh = fs * 0.5;
          return Math.hypot(Math.max(0, Math.abs(c[0] - ctr[0]) - hw), Math.max(0, Math.abs(c[1] - ctr[1]) - hh));
        },
        move: function (g, o, d) {
          d = moveBy([[o.x, o.y]], d);
          g.x = round6(clamp01(o.x + d[0]));
          g.y = round6(clamp01(o.y + d[1]));
        },
        valid: function () { return true; },
      },
    };

    function furnitureOutline(g) { return g.rect ? rectCorners(g.rect, A) : g.points; }

    function centroid(pts) {
      var x = 0, y = 0;
      pts.forEach(function (p) { x += p[0]; y += p[1]; });
      return [x / pts.length, y / pts.length];
    }

    // Does this furniture show width x depth? A rectangle, on a plan with a scale, with Show lengths on.
    function dimsShown(s) { return !!(s.geometry.rect && lengthsOn()); }

    // A label's text size (a fraction of the plan width at zoom 1) stays the same on screen.
    function labelFont(g) { return (g.size * W / view.zoom()).toFixed(3); }


    // Kind names by z, lowest first (walls under doors, so a swing shows over a wall).
    function byZ() {
      return Object.keys(KINDS).sort(function (a, b) { return KINDS[a].z - KINDS[b].z; });
    }

    S.KINDS = KINDS;
    S.byZ = byZ;
  };
})();
