/* lanscape-atlas floor plan page: Draw mode (walls, doors, furniture and labels). Plain
 * ES2017, no libraries, no build step. Loaded with `defer` after floorplan-view.js, the
 * floorplan-draw-*.js modules and atlas-geometry.js, and before floorplan.js, which calls
 * LanscapeFP.drawing.create(ctx) once it has a plan.
 *
 * Drawing is picture only (spec §6): rooms stay the Phase 2 polygons. Shapes are
 * plan_shape rows ({id, kind, geometry, label}); edits stay in memory until the page's
 * "Save changes" posts payload() to /floorplan/shapes.
 *
 * Coordinates are normalized [0, 1] like everything else on the plan, and every client
 * <-> plan conversion goes through LanscapeFP.view (toPlan / toClient). Angles and
 * lengths are measured in aspect-corrected space, (x, y * aspect) with aspect = plan
 * height / width, where the plan is drawn true to shape: plan pixel space (x * width,
 * y * height) is that space scaled by the width, so angles there are the same.
 *
 * The pieces, each its own script (load order is in templates/floorplan.html):
 *   atlas-geometry.js         pure geometry, shared with the page and the server's tests
 *   floorplan-draw-kinds.js   how each shape kind draws, is hit, moves and shows handles
 *   floorplan-draw-tools.js   snapping, the tools, drafting, the rectangle and label boxes
 *   floorplan-draw-select.js  Select: hit testing, drag and nudge
 *   floorplan-draw-edits.js   edits, undo / redo and the re-base after a 409
 *   floorplan-draw.js         this file: one drawing session (state, render, panel, events)
 *
 * create(ctx) builds the session object S that the modules share: the plan, the view, the
 * state (shapes, tool, draft, selection, drag ...) and the helpers. Each module adds its
 * own functions to S; they call each other as S.name() (late bound, so the modules can
 * load in any order among themselves) and keep everything else private.
 *
 * Furniture and labels (issue #11): the Furniture rectangle tool drags corner to
 * corner; in Select a rectangle has four resize handles (the opposite corner stays
 * put) and a rotate handle (Shift: 15 degree steps). A rotated rectangle never leaves
 * the plan: the move, resize or rotate stops where a corner would cross the edge (the
 * server refuses it too). The Furniture outline tool takes clicks like a closed
 * polyline. The Label tool opens a small text box at the click; Enter places it.
 * Furniture and labels have text (a name, optional; the label's text, required),
 * edited in the panel. With a scale a rectangle shows width x depth (Show lengths).
 *
 * Shapes never take pointer events (their SVG groups are pointer-events: none): the
 * Select tool hit-tests geometry in screen pixels instead, so outside Draw mode they
 * are display only and never hide a device or a room.
 */
(function () {
  "use strict";

  var FP = (window.LanscapeFP = window.LanscapeFP || {});
  var G = window.Atlas.geometry;
  var SVGNS = "http://www.w3.org/2000/svg";
  var EDITABLE = "input, textarea, select, button, [contenteditable]";
  var TEXT_MAX = 80; // server: SHAPE_LABEL_MAX

  FP.drawing = {
    // The pure geometry the page and the tests use (Atlas.geometry, atlas-geometry.js).
    geom: G,
    create: create,
  };

  // ------------------------------------------------------------------ instance

  function create(ctx) {
    var plan = ctx.plan, view = ctx.view, UNITS = ctx.units;
    var W = plan.width, H = plan.height, A = H / W;
    var widthMm = plan.width_mm > 0 ? plan.width_mm : 0; // 0: no scale
    var stage = view.stage;
    var rectCorners = G.rectCorners, lengthMm = G.lengthMm;

    // The session the draw modules share. State first; the helpers and DOM refs below
    // are fixed for the session, so the modules copy them once.
    var S = {
      ctx: ctx, plan: plan, view: view, UNITS: UNITS, W: W, H: H, A: A, widthMm: widthMm, stage: stage,
      TEXT_MAX: TEXT_MAX,
      shapes: {}, // id -> {id, kind, geometry, label}; new shapes have ids < 0
      order: [],
      created: {}, updated: {}, deleted: {},
      nextTemp: -1,
      active: false,
      tool: "select",
      draft: [], // wall points so far
      hover: null, // {p: plan point, client: [x, y]} of the last pointer move
      mods: { shift: false, alt: false },
      selectedId: null,
      drag: null,
      rectDrag: null, // Furniture rectangle tool: {from, to, at} while dragging
      pendingLabel: null, // Label tool: the plan point its text box will place
      discarded: false,
      base: {}, // id -> JSON of the server's {geometry, label} this page last saw
      undoStack: [], redoStack: [], // JSON snapshots of the pending state, newest last
      current: null, // snapshot of the state as it is now
      merging: null, // id whose text is being typed: its keystrokes make one entry
    };
    var mods = S.mods;

    var gShapes = svgEl("g", { "class": "fp-shapes" });
    var gTexts = svgEl("g", { "class": "fp-texts" });
    var gLengths = svgEl("g", { "class": "fp-lengths" });
    var gOverlay = svgEl("g", { "class": "fp-draw-overlay" });
    var els = {}; // shape id -> its drawn element, as render() last drew it
    var lengthEls = {}; // shape id -> its measurement labels

    var panel = S.panel = document.getElementById("shape-draw");
    var flipBtn = S.flipBtn = document.getElementById("door-flip");
    var deleteBtn = S.deleteBtn = document.getElementById("shape-delete");
    var undoBtn = S.undoBtn = document.getElementById("draw-undo");
    var redoBtn = S.redoBtn = document.getElementById("draw-redo");
    var textIn = S.textIn = document.getElementById("shape-text");
    var snapBox = S.snapBox = document.getElementById("snap-toggle");
    var lengthsBox = S.lengthsBox = document.getElementById("lengths-toggle");
    var lengthIn = S.lengthIn = document.getElementById("draw-length");
    var labelIn = S.labelIn = document.getElementById("draw-text");
    S.hintEl = document.getElementById("draw-hint");

    function svgEl(tag, attrs) {
      var el = document.createElementNS(SVGNS, tag);
      Object.keys(attrs).forEach(function (k) { el.setAttribute(k, String(attrs[k])); });
      return el;
    }

    function clear(el) {
      while (el.firstChild) { el.removeChild(el.firstChild); }
    }

    function px(p) { return [p[0] * W, p[1] * H]; }
    function fromPx(q) { return [q[0] / W, q[1] / H]; }
    function client(p) { return view.toClient(p[0], p[1]); }
    function f2(v) { return v.toFixed(2); }
    function snapOn() { return !snapBox || snapBox.checked; }
    function lengthsOn() { return widthMm > 0 && (!lengthsBox || lengthsBox.checked); }

    function live() {
      return S.order.filter(function (id) { return S.shapes[id] && !S.deleted[id]; }).map(function (id) { return S.shapes[id]; });
    }

    function fmt(mm) { return UNITS ? UNITS.format(mm, plan.units) : ""; }

    S.svgEl = svgEl; S.clear = clear; S.px = px; S.fromPx = fromPx; S.client = client; S.f2 = f2;
    S.snapOn = snapOn; S.lengthsOn = lengthsOn; S.live = live; S.fmt = fmt;
    S.render = render; S.renderOverlay = renderOverlay; S.renderShape = renderShape; S.updatePanel = updatePanel;

    FP.drawKinds(S);
    FP.drawTools(S);
    FP.drawSelect(S);
    FP.drawEdits(S);

    // ---------------------------------------------------------------- render

    // Every shape is drawn by its kind into the shape layer, or the text layer for a kind
    // with `layer: "texts"`, in z order; measurement labels go in their own layer.
    function render() {
      clear(gShapes);
      clear(gTexts);
      clear(gLengths);
      els = {};
      lengthEls = {};
      var all = live();
      S.byZ().forEach(function (kind) {
        var into = S.KINDS[kind].layer === "texts" ? gTexts : gShapes;
        all.forEach(function (s) {
          if (s.kind === kind) {
            els[s.id] = S.KINDS[kind].draw(s);
            into.appendChild(els[s.id]);
          }
        });
      });
      if (lengthsOn()) {
        all.forEach(function (s) {
          var k = S.KINDS[s.kind];
          var from = gLengths.childNodes.length;
          if (k && k.lengths) {
            k.lengths(s, gLengths);
            lengthEls[s.id] = Array.prototype.slice.call(gLengths.childNodes, from);
          }
        });
      }
      renderOverlay();
    }

    // A drag changes one shape: redraw it in place (and the kinds drawn around it, a
    // door's gap in a wall) instead of every shape on the plan. The result is what
    // render() would draw, in the same place in the same layer; a zoom still redraws all
    // of it, since every size depends on the zoom.
    function renderShape(id) {
      var s = S.shapes[id], k = s && S.KINDS[s.kind];
      var around = k ? live().filter(function (o) { return (k.dependents || []).indexOf(o.kind) >= 0; }) : [];
      var swap = [s].concat(around);
      if (!k || !swap.every(function (o) { return els[o.id] && els[o.id].parentNode; })) {
        render();
        return;
      }
      swap.forEach(function (o) {
        var el = S.KINDS[o.kind].draw(o);
        els[o.id].parentNode.replaceChild(el, els[o.id]);
        els[o.id] = el;
      });
      if (lengthsOn() && k.lengths) {
        var old = lengthEls[id] || [];
        var tmp = svgEl("g", {});
        k.lengths(s, tmp);
        var fresh = Array.prototype.slice.call(tmp.childNodes);
        if (!old.length && fresh.length) {
          render(); // it had no labels in the layer to take the place of
          return;
        }
        if (old.length) {
          fresh.forEach(function (el) { gLengths.insertBefore(el, old[0]); });
          old.forEach(function (el) { gLengths.removeChild(el); });
        }
        lengthEls[id] = fresh;
      }
      renderOverlay();
    }

    function dot(p, cls, k) {
      var q = px(p);
      return svgEl("circle", { "class": cls, cx: f2(q[0]), cy: f2(q[1]), r: ctx.size(k) });
    }

    function renderOverlay() {
      clear(gOverlay);
      if (!S.active) {
        return;
      }
      if (S.rectDrag) {
        var rc = S.rectOf(S.rectDrag.from, S.rectDrag.to);
        var corners = rectCorners(rc, A).map(function (p) { var q = px(p); return f2(q[0]) + "," + f2(q[1]); });
        gOverlay.appendChild(svgEl("polygon", { "class": "fp-wall-draft", points: corners.join(" ") }));
        if (widthMm > 0) {
          var rq = px([rc.cx, rc.cy]);
          var rl = svgEl("text", { "class": "fp-live-length", x: f2(rq[0]), y: f2(rq[1]), "font-size": ctx.size(1.5), "text-anchor": "middle" });
          rl.textContent = fmt(rc.w * widthMm) + " \u00d7 " + fmt(rc.h * widthMm);
          gOverlay.appendChild(rl);
        }
      }
      var t = S.hover && S.draft.length ? S.target(S.hover.p) : null;
      if (S.draft.length) {
        var pts = S.draft.concat(t ? [t.p] : []).map(function (p) { var q = px(p); return f2(q[0]) + "," + f2(q[1]); });
        gOverlay.appendChild(svgEl("polyline", { "class": "fp-wall-draft", points: pts.join(" ") }));
        S.draft.forEach(function (p, i) {
          var start = i === 0 && S.closes() && S.draft.length >= 3;
          gOverlay.appendChild(dot(p, start ? "fp-draft-start" : "fp-draft-pt", start ? 1.1 : 0.5));
        });
        if (t && widthMm > 0) {
          var last = S.draft[S.draft.length - 1], q = px(t.p);
          var label = svgEl("text", { "class": "fp-live-length", x: f2(q[0]), y: f2(q[1]), dx: ctx.size(1.2), dy: ctx.size(-1.2), "font-size": ctx.size(1.5) });
          label.textContent = fmt(lengthMm(last, t.p, widthMm, A));
          gOverlay.appendChild(label);
        }
      }
      var snapAt = null;
      if (t && t.kind === "point") {
        snapAt = t.p;
      } else if (S.hover && !S.draft.length && (S.tool === "wall" || S.tool === "polyline" || S.tool === "furniture-outline" || S.tool === "furniture-rect")) {
        var first = S.target(S.hover.p);
        if (first.kind === "point") { snapAt = first.p; }
      }
      if (snapAt) {
        gOverlay.appendChild(dot(snapAt, "fp-snap", 1.0));
      }
      if (S.hover && S.TOOLS[S.tool].preview) {
        var pv = S.TOOLS[S.tool].preview(S.hover);
        if (pv) { gOverlay.appendChild(pv); }
      }
      var sel = S.selectedId !== null ? S.shapes[S.selectedId] : null;
      if (sel && S.tool === "select" && S.KINDS[sel.kind] && S.KINDS[sel.kind].handles) {
        var hs = S.KINDS[sel.kind].handles(sel.geometry);
        hs.forEach(function (c, i) {
          var p = view.toPlan(c[0], c[1]);
          var rotate = sel.kind === "furniture" && !!sel.geometry.rect && i === 4;
          if (rotate) {
            var corners = hs.slice(0, 2).map(function (q) { return view.toPlan(q[0], q[1]); });
            var a = px([(corners[0][0] + corners[1][0]) / 2, (corners[0][1] + corners[1][1]) / 2]), b = px(p);
            gOverlay.appendChild(svgEl("line", { "class": "fp-handle-line", x1: f2(a[0]), y1: f2(a[1]), x2: f2(b[0]), y2: f2(b[1]) }));
          }
          var h = dot(p, rotate ? "fp-handle fp-handle-rotate" : "fp-handle", 0.7);
          h.setAttribute("data-handle", String(i));
          gOverlay.appendChild(h);
        });
      }
    }

    // --------------------------------------------------------------- panel

    function updatePanelText() {
      var s = S.selectedId !== null ? S.shapes[S.selectedId] : null;
      if (textIn && s && (s.kind === "furniture" || s.kind === "label")) { textIn.value = s.label || ""; }
    }

    function updatePanel() {
      var s = S.selectedId !== null ? S.shapes[S.selectedId] : null;
      if (flipBtn) { flipBtn.disabled = !(s && s.kind === "door"); }
      if (deleteBtn) { deleteBtn.disabled = !s; }
      if (undoBtn) { undoBtn.disabled = !S.undoStack.length; }
      if (redoBtn) { redoBtn.disabled = !S.redoStack.length; }
      if (textIn) {
        var texty = !!(s && (s.kind === "furniture" || s.kind === "label"));
        textIn.disabled = !texty;
        if (document.activeElement !== textIn) { textIn.value = texty && s.label ? s.label : ""; }
        textIn.setAttribute("aria-label", s && s.kind === "label" ? "Label text" : "Furniture name (optional)");
      }
    }

    // ---------------------------------------------------------------- events

    function isEditable(el) {
      return !!(el && el.closest && el.closest(EDITABLE));
    }

    // A field that takes text keeps its own Ctrl+Z; buttons and checkboxes do not.
    function typingIn(el) {
      return !!(el && el.closest && el.closest("input:not([type=checkbox]):not([type=button]), textarea, select, [contenteditable]"));
    }

    var KEYS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

    function onKeyDown(e) {
      if (e.key === "Shift" || e.key === "Alt") {
        mods.shift = e.shiftKey || e.key === "Shift";
        mods.alt = e.altKey || e.key === "Alt";
        if (S.active) {
          if (e.key === "Alt") { e.preventDefault(); }
          renderOverlay();
        }
        return;
      }
      if (S.active && (e.ctrlKey || e.metaKey) && !e.altKey && /^[zy]$/i.test(e.key) && !typingIn(e.target)) {
        if (/y/i.test(e.key) || e.shiftKey) { S.redo(); } else { S.undo(); }
        e.preventDefault();
        return;
      }
      if (!S.active || e.target === lengthIn || isEditable(e.target)) {
        return;
      }
      if (S.draft.length && widthMm > 0 && lengthIn && (S.tool === "wall" || S.tool === "polyline") && !e.ctrlKey && !e.metaKey && !e.altKey && /^[0-9.]$/.test(e.key)) {
        lengthIn.hidden = false;
        lengthIn.focus({ preventScroll: true }); // the key's character lands in the input
        return;
      }
      if (e.key === "Escape") {
        if (S.rectDrag) { S.cancelRect(); } else if (S.draft.length) { S.cancelDraft(); } else { S.select(null); }
      } else if (e.key === "Enter") {
        if (S.tool === "polyline" && S.draft.length >= 2) {
          S.finishWall(false);
        } else if (S.tool === "furniture-outline" && S.draft.length >= 2) {
          S.finishWall(true);
        } else {
          return;
        }
      } else if ((e.key === "Delete" || e.key === "Backspace") && S.selectedId !== null) {
        S.remove(S.selectedId);
      } else if (KEYS[e.key] && S.selectedId !== null && S.tool === "select") {
        S.nudge(KEYS[e.key]);
      } else {
        return;
      }
      e.preventDefault();
    }

    function onKeyUp(e) {
      if (e.key === "Shift" || e.key === "Alt") {
        mods.shift = e.key === "Shift" ? false : e.shiftKey;
        mods.alt = e.key === "Alt" ? false : e.altKey;
        if (S.active) { renderOverlay(); }
      }
    }

    function onMove(e) {
      if (!S.active || S.drag) {
        return;
      }
      mods.shift = e.shiftKey;
      mods.alt = e.altKey;
      S.hover = { p: view.toPlan(e.clientX, e.clientY), client: [e.clientX, e.clientY] };
      S.placeLengthInput(e);
      renderOverlay();
    }

    function wire() {
      var svg = ctx.svg;
      svg.addEventListener("pointermove", onMove);
      svg.addEventListener("pointerleave", function () {
        if (S.active && !S.drag) {
          S.hover = null;
          renderOverlay();
        }
      });
      svg.addEventListener("pointerdown", function (e) {
        if (S.active && e.button === 0 && S.TOOLS[S.tool].down) { S.TOOLS[S.tool].down(e); }
      });
      svg.addEventListener("click", function (e) {
        if (!S.active || !S.TOOLS[S.tool].click) {
          return;
        }
        mods.shift = e.shiftKey;
        mods.alt = e.altKey;
        S.TOOLS[S.tool].click(e);
      });
      svg.addEventListener("dblclick", function (e) {
        if (S.active && S.TOOLS[S.tool].dblclick) {
          e.preventDefault();
          S.TOOLS[S.tool].dblclick(e);
        }
      });
      document.addEventListener("keydown", onKeyDown);
      document.addEventListener("keyup", onKeyUp);
      window.addEventListener("blur", function () { mods.shift = false; mods.alt = false; });
      if (lengthIn) {
        lengthIn.addEventListener("keydown", function (e) {
          if (e.key === "Enter") {
            e.preventDefault();
            S.typedLength();
          } else if (e.key === "Escape") {
            e.preventDefault();
            S.cancelDraft();
          }
        });
        lengthIn.addEventListener("input", function () { lengthIn.classList.remove("error"); });
      }
      if (panel) {
        panel.addEventListener("click", function (e) {
          var b = e.target.closest && e.target.closest("[data-tool]");
          if (b) { S.setTool(b.getAttribute("data-tool")); }
        });
      }
      if (flipBtn) {
        flipBtn.addEventListener("click", function () {
          var s = S.selectedId !== null ? S.shapes[S.selectedId] : null;
          if (s && s.kind === "door") {
            s.geometry.flip = (s.geometry.flip + 1) % 4;
            S.touch(s.id);
          }
        });
      }
      if (deleteBtn) {
        deleteBtn.addEventListener("click", function () {
          if (S.selectedId !== null) { S.remove(S.selectedId); }
        });
      }
      if (undoBtn) { undoBtn.addEventListener("click", S.undo); }
      if (redoBtn) { redoBtn.addEventListener("click", S.redo); }
      if (textIn) {
        textIn.addEventListener("focus", function () { S.merging = null; });
        textIn.addEventListener("input", function () {
          var s = S.selectedId !== null ? S.shapes[S.selectedId] : null;
          if (!s || (s.kind !== "furniture" && s.kind !== "label")) {
            return;
          }
          var text = textIn.value.slice(0, TEXT_MAX);
          if (s.kind === "label" && !text.trim()) {
            return; // a label always has text; the box shows the old text again on leaving
          }
          s.label = text;
          S.touch(s.id, s.id); // typing in the box is one undo step, not one per key
        });
        textIn.addEventListener("change", updatePanelText);
        textIn.addEventListener("blur", updatePanelText);
        textIn.addEventListener("keydown", function (e) {
          if (e.key === "Enter" || e.key === "Escape") {
            e.preventDefault();
            textIn.blur();
            stage.focus({ preventScroll: true });
          }
        });
      }
      if (labelIn) {
        labelIn.addEventListener("keydown", function (e) {
          if (e.key === "Enter") {
            e.preventDefault();
            S.placeLabel(true);
          } else if (e.key === "Escape") {
            e.preventDefault();
            S.closeLabel();
            stage.focus({ preventScroll: true });
          }
        });
        // Leaving the box keeps what was typed (Escape and Enter clear it first).
        labelIn.addEventListener("blur", function () {
          if (S.pendingLabel && labelIn.value.trim()) {
            S.placeLabel(false);
          } else {
            S.closeLabel();
          }
        });
      }
      if (snapBox) { snapBox.addEventListener("change", renderOverlay); }
      if (lengthsBox) { lengthsBox.addEventListener("change", render); }
    }

    // ------------------------------------------------------------------ load

    (ctx.shapes || []).forEach(function (s) {
      if (s && typeof s.id === "number" && s.geometry && typeof s.geometry === "object") {
        S.shapes[s.id] = { id: s.id, kind: String(s.kind), geometry: s.geometry, label: s.label === undefined ? null : s.label };
        S.order.push(s.id);
        S.base[s.id] = S.shapeKey(S.shapes[s.id]);
      }
    });
    S.resetHistory();
    wire();
    render();

    return {
      // The SVG groups floorplan.js stacks: shapes under rooms, lengths over room
      // labels, the overlay (drafts, previews, handles) on top.
      layers: { shapes: gShapes, texts: gTexts, lengths: gLengths, overlay: gOverlay },
      redraw: render,
      setActive: function (on) {
        S.active = !!on;
        if (panel) { panel.hidden = !S.active; }
        if (!S.active) {
          S.endDrag();
          S.drag = null;
          S.cancelRect();
          S.closeLabel();
          S.draft = [];
          S.hover = null;
          S.selectedId = null;
          S.showLengthInput();
        }
        S.setTool(S.active ? S.tool : "select");
      },
      // Select-tool presses on a shape or handle drag it instead of panning the view.
      noPan: function (e) {
        if (S.active && S.tool === "furniture-rect") {
          return true; // a drag draws the rectangle
        }
        return S.active && S.tool === "select" && !!e && S.hitAt(e.clientX, e.clientY) !== null;
      },
      interrupt: function () {
        S.cancelDrag();
        S.cancelRect();
      },
      // Draw room: a corner within SNAP_PX of a wall corner takes it exactly.
      snapToWalls: function (p) {
        if (!snapOn() || mods.alt) {
          return null;
        }
        var s = S.snap(p, { rooms: false, grid: false });
        return s.kind === "point" ? s.p : null;
      },
      dirtyCount: function () {
        if (S.discarded) {
          return 0;
        }
        return Object.keys(S.created).length + Object.keys(S.updated).length + Object.keys(S.deleted).length;
      },
      discard: function () { S.discarded = true; S.resetHistory(); updatePanel(); },
      conflicts: S.conflictsWith,
      rebase: S.rebaseOnto,
      payload: function () {
        var creates = [], updates = [];
        S.order.forEach(function (id) {
          var s = S.shapes[id];
          if (!s || S.deleted[id]) {
            return;
          }
          if (id < 0) {
            creates.push({ kind: s.kind, geometry: s.geometry, label: s.label });
          } else if (S.updated[id]) {
            updates.push({ id: id, geometry: s.geometry, label: s.label });
          }
        });
        return {
          creates: creates,
          updates: updates,
          deletes: Object.keys(S.deleted).map(Number),
          based_on: ctx.batch || 0,
        };
      },
    };
  }
})();
