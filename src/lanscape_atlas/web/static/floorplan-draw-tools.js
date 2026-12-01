/* lanscape-atlas floor plan page, Draw mode: snapping, the tools and drafting.
 * Plain ES2017, no libraries, no build step. Loaded with `defer` after
 * atlas-geometry.js and floorplan-draw-kinds.js, before floorplan-draw.js, which calls
 * LanscapeFP.drawTools(S) once per drawing session.
 *
 * Tools (TOOLS): Select, Wall (two clicks), Polyline (clicks add corners; double-click
 * or Enter ends it, a click on the first corner closes it, Escape cancels), Door (hover
 * a wall to preview, click to place), the Furniture rectangle and outline tools and the
 * Label tool. After a wall's first point, typing a length (LanscapeFP.units formats) and
 * Enter puts the next point at exactly that length toward the pointer; only on a plan
 * with a scale. Shift locks the segment to 0/45/90 degrees (aspect-corrected).
 * Snapping (toolbar toggle, on by default; Alt held suppresses it): wall corners and room
 * corners within SNAP_PX screen pixels, else the grid (blank plans, and image plans with
 * a scale). Each tool says what a press, click, double-click and hover do.
 *
 * S is the session object floorplan-draw.js builds. This file adds S.snap, S.target,
 * S.TOOLS, S.setTool and the draft and rectangle helpers the other modules call.
 */
(function () {
  "use strict";

  var FP = (window.LanscapeFP = window.LanscapeFP || {});
  var G = window.Atlas.geometry;
  var SNAP_PX = 8; // wall and room corners this close (screen px) snap
  var DOOR_PX = 12; // Door: a wall this close takes the door
  var SAME_PX = 3; // a click this close to the previous point is the same point
  var MAX_POINTS = 500; // per wall (server: WALL_MAX_POINTS)
  var DOOR_MM = { metric: 800, imperial: 812.8 }; // 80 cm / 32 in
  var DOOR_NO_SCALE = 0.04; // default door width without a scale: 4% of the plan width
  var MIN_DRAG_PX = 6; // a furniture rectangle drag shorter than this is no rectangle
  var LABEL_SIZE = 0.02; // a new label's text height, as a fraction of the plan width

  FP.drawTools = function (S) {
    var ctx = S.ctx;
    var plan = S.plan;
    var view = S.view;
    var UNITS = S.UNITS;
    var W = S.W;
    var A = S.A;
    var widthMm = S.widthMm;
    var stage = S.stage;
    var mods = S.mods;
    var TEXT_MAX = S.TEXT_MAX;
    var px = S.px;
    var fromPx = S.fromPx;
    var client = S.client;
    var live = S.live;
    var snapOn = S.snapOn;
    var panel = S.panel;
    var hintEl = S.hintEl;
    var lengthIn = S.lengthIn;
    var labelIn = S.labelIn;
    var round6 = G.round6;
    var round4 = G.round4;
    var clamp = G.clamp;
    var clamp01 = G.clamp01;
    var roundPt = G.roundPt;
    var dist = G.dist;
    var segDist = G.segDist;
    var segments = G.segments;
    var lockAngle = G.lockAngle;
    var pointAtLength = G.pointAtLength;

    // Every live wall corner, except corner `skip.index` of shape `skip.id`.
    function wallCorners(skip, fn) {
      live().forEach(function (s) {
        var k = S.KINDS[s.kind];
        if (!k || !k.corners) {
          return;
        }
        k.corners(s.geometry).forEach(function (q, i) {
          if (!skip || skip.id !== s.id || skip.index !== i) { fn(q); }
        });
      });
    }

    function gridStep() {
      if (!UNITS || !(widthMm > 0)) {
        return null;
      }
      var mm = UNITS.grid(plan.units).minor;
      return [mm / widthMm, mm / (widthMm * A)];
    }

    // Snap plan point p: the nearest wall corner (or room corner, opts.rooms) within
    // SNAP_PX screen px, else the grid (opts.grid). {p, kind: "point"|"grid"|null}.
    function snap(p, opts) {
      if (!snapOn() || mods.alt) {
        return { p: p, kind: null };
      }
      var c = client(p);
      var best = null, bestD = SNAP_PX + 1e-9;
      function consider(q) {
        var d = dist(c, client(q));
        if (d < bestD) {
          best = q;
          bestD = d;
        }
      }
      wallCorners(opts.skip, consider);
      if (opts.rooms) {
        ctx.roomCorners().forEach(consider);
      }
      if (best) {
        return { p: [best[0], best[1]], kind: "point" };
      }
      var g = opts.grid ? gridStep() : null;
      if (g) {
        return { p: [clamp01(Math.round(p[0] / g[0]) * g[0]), clamp01(Math.round(p[1] / g[1]) * g[1])], kind: "grid" };
      }
      return { p: p, kind: null };
    }

    // Where the next wall point goes for a pointer at plan point raw.
    function target(raw) {
      var p = [clamp01(raw[0]), clamp01(raw[1])];
      var last = S.draft.length ? S.draft[S.draft.length - 1] : null;
      if (last && mods.shift) {
        return { p: roundPt(lockAngle(last, p, A)), kind: "lock" };
      }
      var s = snap(p, { rooms: true, grid: true });
      return { p: roundPt(s.p), kind: s.kind };
    }

    // ----------------------------------------------------------- drafting

    function setHint(text) {
      if (hintEl) { hintEl.textContent = text; }
    }

    // Does a click on the first corner close the draft? (Polyline and furniture outline.)
    function closes() { return S.tool === "polyline" || S.tool === "furniture-outline"; }

    function showLengthInput() {
      var want = S.active && widthMm > 0 && S.draft.length > 0 && (S.tool === "wall" || S.tool === "polyline");
      if (!lengthIn) {
        return;
      }
      if (!want) {
        lengthIn.value = "";
        lengthIn.classList.remove("error");
        if (document.activeElement === lengthIn) { stage.focus({ preventScroll: true }); }
      }
      lengthIn.hidden = !want;
    }

    function placeLengthInput(e) {
      if (!lengthIn || lengthIn.hidden) {
        return;
      }
      var r = stage.getBoundingClientRect();
      lengthIn.style.left = clamp(e.clientX - r.left + 16, 0, Math.max(0, r.width - 110)) + "px";
      lengthIn.style.top = clamp(e.clientY - r.top + 16, 0, Math.max(0, r.height - 30)) + "px";
    }

    function cancelDraft() {
      S.draft = [];
      showLengthInput();
      S.renderOverlay();
    }

    // Is p the same point as the last draft point (on screen)?
    function sameAsLast(p) {
      var last = S.draft[S.draft.length - 1];
      return (last[0] === p[0] && last[1] === p[1]) || dist(client(last), client(p)) < SAME_PX;
    }

    function finishWall(closed) {
      var pts = S.draft;
      S.draft = [];
      showLengthInput();
      if (S.tool === "furniture-outline") {
        var last = pts[pts.length - 1];
        if (pts.length > 3 && last[0] === pts[0][0] && last[1] === pts[0][1]) { pts.pop(); }
        if (pts.length >= 3) {
          S.select(S.add("furniture", { points: pts }));
        } else {
          ctx.status("An outline needs at least 3 corners.", true);
          S.renderOverlay();
        }
        return;
      }
      if (pts.length >= (closed ? 3 : 2)) {
        S.add("wall", { points: pts, closed: closed });
      } else {
        S.renderOverlay();
      }
    }

    // Add point p to the draft; the Wall tool finishes on its second point.
    function addPoint(p) {
      if (S.draft.length && sameAsLast(p)) {
        return; // a double-click, or a click on the same spot: never a zero-length wall
      }
      S.draft.push(p);
      if (S.tool === "wall" && S.draft.length === 2) {
        finishWall(false);
        return;
      }
      if (S.draft.length >= MAX_POINTS) {
        finishWall(false);
        return;
      }
      showLengthInput();
      S.renderOverlay();
    }

    function typedLength() {
      var text = lengthIn.value;
      if (!text.trim()) {
        if (S.tool === "polyline" && S.draft.length >= 2) { finishWall(false); }
        return;
      }
      var got = UNITS.parse(text);
      if (got.error) {
        lengthIn.classList.add("error");
        ctx.status(got.error, true);
        return;
      }
      var from = S.draft[S.draft.length - 1];
      var toward = S.hover ? [clamp01(S.hover.p[0]), clamp01(S.hover.p[1])] : null;
      if (toward && mods.shift) { toward = lockAngle(from, toward, A); }
      var p = toward ? pointAtLength(from, toward, got.mm, widthMm, A) : null;
      if (!p) {
        ctx.status("Point at where the wall goes first, then type its length.", true);
        return;
      }
      if (p[0] < -1e-9 || p[0] > 1 + 1e-9 || p[1] < -1e-9 || p[1] > 1 + 1e-9) {
        lengthIn.classList.add("error");
        ctx.status("That length runs off the plan.", true);
        return;
      }
      lengthIn.value = "";
      lengthIn.classList.remove("error");
      addPoint(roundPt(p));
    }

    // ---------------------------------------------------------------- tools

    function doorWidth() {
      return widthMm > 0 ? DOOR_MM[plan.units === "metric" ? "metric" : "imperial"] / widthMm : DOOR_NO_SCALE;
    }

    // The door the Door tool would place for a pointer at client c: on the nearest
    // wall segment within DOOR_PX, centred under the pointer but kept on the segment.
    function doorAt(c) {
      var best = null, bestD = DOOR_PX + 1e-9;
      live().forEach(function (s) {
        if (s.kind !== "wall") {
          return;
        }
        segments(s.geometry).forEach(function (seg) {
          var d = segDist(c, client(seg[0]), client(seg[1]));
          if (d < bestD) {
            best = seg;
            bestD = d;
          }
        });
      });
      if (!best) {
        return null;
      }
      var P = px(best[0]), Q = px(best[1]);
      var len = dist(P, Q);
      var w = Math.min(doorWidth(), 1);
      var q = px(view.toPlan(c[0], c[1]));
      var t = ((q[0] - P[0]) * (Q[0] - P[0]) + (q[1] - P[1]) * (Q[1] - P[1])) / (len * len);
      var half = w * W / 2 / len;
      t = half >= 0.5 ? 0.5 : clamp(t, half, 1 - half);
      var centre = fromPx([P[0] + (Q[0] - P[0]) * t, P[1] + (Q[1] - P[1]) * t]);
      return {
        x: round6(clamp01(centre[0])),
        y: round6(clamp01(centre[1])),
        angle: round4(Math.atan2(Q[1] - P[1], Q[0] - P[0]) * 180 / Math.PI),
        width: round6(w),
        flip: 0,
      };
    }

    function drawClick(e) {
      var raw = view.toPlan(e.clientX, e.clientY);
      if (closes() && S.draft.length >= 3 && dist([e.clientX, e.clientY], client(S.draft[0])) <= SNAP_PX) {
        finishWall(true);
        return;
      }
      if (!S.draft.length) {
        var first = target(raw);
        S.draft = [first.p];
        showLengthInput();
        placeLengthInput(e);
        S.renderOverlay();
        return;
      }
      addPoint(target(raw).p);
    }

    // Tools: click / dblclick / down (pointerdown) / preview (hover overlay) / hint.
    var TOOLS = {
      select: {
        hint: "Click a wall or door to select it. Drag to move it, drag a corner or a door's end to change it, " +
          "Delete removes it, arrow keys nudge it.",
        down: function (e) {
          var hit = S.hitAt(e.clientX, e.clientY);
          if (!hit) {
            S.select(null);
            return;
          }
          e.preventDefault(); // no text selection; it also stops the press focusing the stage
          stage.focus({ preventScroll: true }); // so Delete and the arrow keys reach us
          if (hit.id !== S.selectedId) { S.select(hit.id); }
          S.startDrag(e, hit);
        },
      },
      wall: {
        hint: "Click the wall's start, then its end. After the first click you can type a length and press Enter.",
        click: drawClick,
      },
      polyline: {
        hint: "Click to add corners. Double-click or Enter ends the wall, a click on the first corner closes it, " +
          "Escape cancels. Type a length and press Enter for an exact segment.",
        click: drawClick,
        dblclick: function () {
          if (S.draft.length >= 2) { finishWall(false); }
        },
      },
      "furniture-rect": {
        hint: "Drag from one corner of the furniture to the opposite corner. Then select it to rotate or resize it " +
          "(the round handle above it turns it) and to name it.",
        down: startRect,
      },
      "furniture-outline": {
        hint: "Click to add the outline's corners. Double-click or Enter finishes it, a click on the first corner " +
          "closes it, Escape cancels.",
        click: drawClick,
        dblclick: function () {
          if (S.draft.length >= 2) { finishWall(true); }
        },
      },
      label: {
        hint: "Click where the text goes, type it and press Enter. Escape cancels.",
        click: function (e) {
          var p = target(view.toPlan(e.clientX, e.clientY)).p;
          openLabel(p, e);
        },
      },
      door: {
        hint: "Point at a wall to see the door, then click to place it. Select it to change its width or flip it.",
        click: function (e) {
          var g = doorAt([e.clientX, e.clientY]);
          if (!g) {
            ctx.status("Point at a wall to place a door on it.", true);
            return;
          }
          S.add("door", g);
        },
        preview: function (h) {
          var g = doorAt(h.client);
          if (!g) {
            return null;
          }
          var el = S.KINDS.door.draw({ id: 0, kind: "door", geometry: g });
          el.setAttribute("class", "fp-door fp-door-preview");
          return el;
        },
      },
    };

    function setTool(next) {
      if (!TOOLS[next]) {
        return;
      }
      S.tool = next;
      cancelDraft();
      closeLabel();
      cancelRect();
      if (next !== "select") { S.selectedId = null; }
      ctx.app.setAttribute("data-tool", next);
      var btns = panel ? panel.querySelectorAll("[data-tool]") : [];
      for (var i = 0; i < btns.length; i += 1) {
        btns[i].setAttribute("aria-pressed", btns[i].getAttribute("data-tool") === next ? "true" : "false");
      }
      setHint(TOOLS[next].hint);
      S.render();
      S.updatePanel();
    }

    // ------------------------------------------- furniture rectangle, label box

    // The axis-aligned rect (angle 0) between two plan points.
    function rectOf(a, b) {
      return {
        cx: round6((a[0] + b[0]) / 2),
        cy: round6((a[1] + b[1]) / 2),
        w: round6(Math.abs(b[0] - a[0])),
        h: round6(Math.abs(b[1] - a[1]) * A),
        angle: 0,
      };
    }

    function endRect() {
      document.removeEventListener("pointermove", onRectMove);
      document.removeEventListener("pointerup", onRectUp);
      document.removeEventListener("pointercancel", cancelRect);
    }

    function cancelRect() {
      endRect();
      if (S.rectDrag) {
        S.rectDrag = null;
        S.renderOverlay();
      }
    }

    function startRect(e) {
      e.preventDefault(); // no text selection while dragging
      stage.focus({ preventScroll: true });
      cancelRect();
      var p = target(view.toPlan(e.clientX, e.clientY)).p;
      S.rectDrag = { from: p, to: p, at: [e.clientX, e.clientY] };
      document.addEventListener("pointermove", onRectMove);
      document.addEventListener("pointerup", onRectUp);
      document.addEventListener("pointercancel", cancelRect);
    }

    function onRectMove(e) {
      if (!S.rectDrag) {
        return;
      }
      mods.shift = e.shiftKey;
      mods.alt = e.altKey;
      S.rectDrag.to = target(view.toPlan(e.clientX, e.clientY)).p;
      S.rectDrag.end = [e.clientX, e.clientY];
      S.renderOverlay();
    }

    function onRectUp(e) {
      var d = S.rectDrag;
      endRect();
      S.rectDrag = null;
      if (!d) {
        return;
      }
      var to = target(view.toPlan(e.clientX, e.clientY)).p;
      var a = client(d.from), b = client(to);
      var r = rectOf(d.from, to);
      if (Math.abs(a[0] - b[0]) < MIN_DRAG_PX || Math.abs(a[1] - b[1]) < MIN_DRAG_PX || !(r.w > 0) || !(r.h > 0)) {
        ctx.status("Drag from one corner to the opposite corner to size the furniture.", true);
        S.renderOverlay();
        return;
      }
      S.select(S.add("furniture", { rect: r }));
    }

    function closeLabel() {
      S.pendingLabel = null;
      if (labelIn) {
        labelIn.value = "";
        labelIn.hidden = true;
      }
    }

    function openLabel(p, e) {
      if (!labelIn) {
        return;
      }
      S.pendingLabel = p;
      var r = stage.getBoundingClientRect();
      labelIn.style.left = clamp(e.clientX - r.left, 0, Math.max(0, r.width - 170)) + "px";
      labelIn.style.top = clamp(e.clientY - r.top, 0, Math.max(0, r.height - 30)) + "px";
      labelIn.value = "";
      labelIn.hidden = false;
      labelIn.focus({ preventScroll: true });
    }

    function placeLabel(refocus) {
      var text = labelIn.value.trim();
      if (!S.pendingLabel || !text) {
        ctx.status("Type the label's text first.", true);
        return;
      }
      var p = S.pendingLabel;
      closeLabel();
      if (refocus !== false) { stage.focus({ preventScroll: true }); }
      S.select(S.add("label", { x: round6(clamp01(p[0])), y: round6(clamp01(p[1])), size: LABEL_SIZE }, text.slice(0, TEXT_MAX)));
    }

    S.TOOLS = TOOLS;
    S.cancelDraft = cancelDraft;
    S.cancelRect = cancelRect;
    S.closeLabel = closeLabel;
    S.closes = closes;
    S.finishWall = finishWall;
    S.placeLabel = placeLabel;
    S.placeLengthInput = placeLengthInput;
    S.rectOf = rectOf;
    S.setTool = setTool;
    S.showLengthInput = showLengthInput;
    S.snap = snap;
    S.target = target;
    S.typedLength = typedLength;
  };
})();
