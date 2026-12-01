/* lanscape-atlas floor plan page, Draw mode: Select, drag and nudge. Plain ES2017, no
 * libraries, no build step. Loaded with `defer` after floorplan-draw-kinds.js, before
 * floorplan-draw.js, which calls LanscapeFP.drawSelect(S) once per drawing session.
 *
 * Shapes never take pointer events (their SVG groups are pointer-events: none): the
 * Select tool hit-tests geometry in screen pixels instead (hitAt), so outside Draw mode
 * they are display only and never hide a device or a room. While a shape is dragged
 * only that shape is redrawn (S.renderShape); the edit is recorded once, on the drop.
 *
 * S is the session object floorplan-draw.js builds. This file adds S.hitAt, S.startDrag,
 * S.endDrag, S.cancelDrag and S.nudge.
 */
(function () {
  "use strict";

  var FP = (window.LanscapeFP = window.LanscapeFP || {});
  var G = window.Atlas.geometry;
  var HIT_PX = 8; // Select: a shape or handle this close is under the pointer
  var DRAG_PX = 3; // a Select press that moves less than this is a click
  var NUDGE = 0.005; // arrow-key step, as for devices

  FP.drawSelect = function (S) {
    var ctx = S.ctx;
    var view = S.view;
    var mods = S.mods;
    var client = S.client;
    var live = S.live;
    var copy = G.copy;
    var dist = G.dist;

    // The handle or shape under client (x, y): {id, handle (index or null)} or null.
    function hitAt(x, y) {
      var c = [x, y];
      var sel = S.selectedId !== null ? S.shapes[S.selectedId] : null;
      if (sel && !S.deleted[sel.id] && S.KINDS[sel.kind] && S.KINDS[sel.kind].handles) {
        var hs = S.KINDS[sel.kind].handles(sel.geometry);
        for (var i = 0; i < hs.length; i += 1) {
          if (dist(c, hs[i]) <= HIT_PX) { return { id: sel.id, handle: i }; }
        }
      }
      // Highest z first, and the first kind with anything in reach wins: a door sits on
      // its wall, so the door is picked.
      var kinds = S.byZ().reverse();
      for (var k = 0; k < kinds.length; k += 1) {
        var best = null, bestD = HIT_PX + 1e-9;
        live().forEach(function (s) {
          if (s.kind !== kinds[k]) {
            return;
          }
          var d = S.KINDS[s.kind].hit(s.geometry, c, s);
          if (d < bestD) {
            best = s;
            bestD = d;
          }
        });
        if (best) {
          return { id: best.id, handle: null };
        }
      }
      return null;
    }

    function endDrag() {
      document.removeEventListener("pointermove", onDragMove);
      document.removeEventListener("pointerup", onDragUp);
      document.removeEventListener("pointercancel", cancelDrag);
    }

    function startDrag(e, hit) {
      endDrag();
      var s = S.shapes[hit.id];
      S.drag = { id: hit.id, handle: hit.handle, orig: copy(s.geometry), start: view.toPlan(e.clientX, e.clientY), at: [e.clientX, e.clientY], moved: false };
      document.addEventListener("pointermove", onDragMove);
      document.addEventListener("pointerup", onDragUp);
      document.addEventListener("pointercancel", cancelDrag);
    }

    function onDragMove(e) {
      if (!S.drag) {
        return;
      }
      if (!S.drag.moved && dist(S.drag.at, [e.clientX, e.clientY]) < DRAG_PX) {
        return;
      }
      S.drag.moved = true;
      mods.shift = e.shiftKey;
      mods.alt = e.altKey;
      var s = S.shapes[S.drag.id], k = S.KINDS[s.kind];
      var raw = view.toPlan(e.clientX, e.clientY);
      s.geometry = copy(S.drag.orig);
      if (S.drag.handle !== null) {
        k.dragHandle(s, S.drag.handle, raw);
      } else {
        k.move(s.geometry, S.drag.orig, [raw[0] - S.drag.start[0], raw[1] - S.drag.start[1]]);
      }
      S.renderShape(S.drag.id); // only this shape changed: not a redraw of the whole plan
    }

    function onDragUp() {
      endDrag();
      var d = S.drag;
      S.drag = null;
      if (!d || !d.moved) {
        return;
      }
      var s = S.shapes[d.id];
      if (!S.KINDS[s.kind].valid(s.geometry)) {
        s.geometry = d.orig;
        ctx.status(S.KINDS[s.kind].invalid || "Two corners of a wall can't be on the same point: moved back.", true);
        S.render();
        return;
      }
      if (JSON.stringify(s.geometry) !== JSON.stringify(d.orig)) {
        S.touch(d.id);
      } else {
        S.render();
      }
    }

    function cancelDrag() {
      endDrag();
      if (S.drag) {
        S.shapes[S.drag.id].geometry = S.drag.orig;
        S.drag = null;
        S.render();
      }
    }

    function nudge(step) {
      var s = S.selectedId !== null ? S.shapes[S.selectedId] : null;
      if (!s || !S.KINDS[s.kind].move) {
        return;
      }
      var orig = copy(s.geometry);
      S.KINDS[s.kind].move(s.geometry, orig, [step[0] * NUDGE, step[1] * NUDGE]);
      if (JSON.stringify(s.geometry) !== JSON.stringify(orig)) { S.touch(s.id); }
    }

    S.cancelDrag = cancelDrag;
    S.endDrag = endDrag;
    S.hitAt = hitAt;
    S.nudge = nudge;
    S.startDrag = startDrag;
  };
})();
