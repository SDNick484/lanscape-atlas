/* lanscape-atlas floor plan page, Draw mode: the edit operations, undo / redo and the
 * re-base after a 409. Plain ES2017, no libraries, no build step. Loaded with `defer`
 * before floorplan-draw.js, which calls LanscapeFP.drawEdits(S) once per drawing session.
 *
 * Edits stay in memory until the page's "Save changes" posts the payload. History keeps
 * one entry per completed gesture: every edit funnels through changed(), which runs once
 * per drop, click or key (a drag is not one call per pointermove). Shapes saved on the
 * server have ids above 0, new ones ids below 0.
 *
 * S is the session object floorplan-draw.js builds. This file adds S.add, S.touch,
 * S.remove, S.select, S.changed, S.undo, S.redo, S.canAct, S.resetHistory,
 * S.conflictsWith and S.rebaseOnto.
 */
(function () {
  "use strict";

  var FP = (window.LanscapeFP = window.LanscapeFP || {});
  var G = window.Atlas.geometry;
  var HISTORY_MAX = 100; // undo steps kept

  FP.drawEdits = function (S) {
    var ctx = S.ctx;
    var copy = G.copy;

    // One entry per completed gesture: every edit funnels through changed(), which
    // runs once per drop, click or key (a drag is not one call per pointermove).

    function snapshot() {
      return JSON.stringify({ shapes: S.shapes, order: S.order, created: S.created, updated: S.updated, deleted: S.deleted, nextTemp: S.nextTemp });
    }

    function restore(json) {
      var o = JSON.parse(json);
      S.shapes = o.shapes; S.order = o.order; S.created = o.created; S.updated = o.updated; S.deleted = o.deleted; S.nextTemp = o.nextTemp;
      S.current = json;
      if (S.selectedId !== null && (!S.shapes[S.selectedId] || S.deleted[S.selectedId])) { S.selectedId = null; }
      ctx.changed();
      S.render();
      S.updatePanel();
    }

    function resetHistory() {
      S.undoStack = []; S.redoStack = []; S.merging = null;
      S.current = snapshot();
    }

    function canAct() { return S.active && !S.drag && !S.rectDrag && !S.pendingLabel; }

    function undo() {
      if (!S.undoStack.length || !canAct()) { return; }
      S.redoStack.push(S.current);
      S.merging = null;
      restore(S.undoStack.pop());
    }

    function redo() {
      if (!S.redoStack.length || !canAct()) { return; }
      S.undoStack.push(S.current);
      S.merging = null;
      restore(S.redoStack.pop());
    }

    function changed(mergeId) {
      var same = mergeId !== undefined && S.merging === mergeId && S.undoStack.length;
      S.merging = mergeId === undefined ? null : mergeId;
      if (!same) {
        S.undoStack.push(S.current);
        if (S.undoStack.length > HISTORY_MAX) { S.undoStack.shift(); }
      }
      S.redoStack = [];
      S.current = snapshot();
      ctx.changed();
      S.render();
      S.updatePanel();
    }

    function add(kind, geometry, text) {
      var id = S.nextTemp;
      S.nextTemp -= 1;
      S.shapes[id] = { id: id, kind: kind, geometry: geometry, label: text === undefined ? null : text };
      S.order.push(id);
      S.created[id] = true;
      changed();
      return id;
    }

    function touch(id, mergeId) {
      if (id > 0) { S.updated[id] = true; }
      changed(mergeId);
    }

    function remove(id) {
      if (id < 0) {
        delete S.shapes[id];
        delete S.created[id];
        S.order = S.order.filter(function (x) { return x !== id; });
      } else {
        S.deleted[id] = true;
        delete S.updated[id];
      }
      if (S.selectedId === id) { S.selectedId = null; }
      changed();
    }

    function select(id) {
      S.selectedId = id;
      S.render();
      S.updatePanel();
    }

    // ---------------------------------------------------- re-base after a 409

    function shapeKey(s) { return JSON.stringify([s.geometry, s.label === undefined ? null : s.label]); }

    // Pending edits and deletes of saved shapes whose server copy changed or vanished
    // since this page loaded: [{id, kind, removed}]. New shapes never conflict.
    function conflictsWith(server) {
      var byId = {};
      server.forEach(function (s) { byId[s.id] = s; });
      var out = [];
      Object.keys(S.updated).concat(Object.keys(S.deleted)).map(Number).forEach(function (id) {
        var cur = byId[id];
        if (S.deleted[id] && !cur) {
          return; // already gone: nothing to delete, nothing lost
        }
        if (!cur || shapeKey(cur) !== S.base[id]) {
          out.push({ id: id, kind: (S.shapes[id] || {}).kind || "shape", removed: !cur });
        }
      });
      return out;
    }

    // Put the pending drawing on top of the server's current shapes. Unedited shapes
    // take the server's copy, new shapes stay, and a conflicting edit is dropped (the
    // server's copy wins) only when `drop` is true; otherwise nothing changes.
    function rebaseOnto(server, batch, drop) {
      var found = conflictsWith(server);
      if (found.length && !drop) {
        return found;
      }
      var byId = {};
      server.forEach(function (s) { byId[s.id] = s; });
      found.forEach(function (c) { delete S.updated[c.id]; delete S.deleted[c.id]; });
      Object.keys(S.deleted).forEach(function (id) { if (!byId[id]) { delete S.deleted[id]; } });
      var next = [];
      server.forEach(function (s) {
        if (!(s && typeof s.id === "number" && s.geometry && typeof s.geometry === "object")) { return; }
        next.push(s.id);
        S.base[s.id] = shapeKey(s);
        if (!S.updated[s.id]) {
          S.shapes[s.id] = { id: s.id, kind: String(s.kind), geometry: s.geometry, label: s.label === undefined ? null : s.label };
        }
      });
      S.order.forEach(function (id) {
        if (id > 0 && byId[id] === undefined) {
          delete S.shapes[id]; delete S.updated[id]; delete S.base[id];
        } else if (id < 0 && S.shapes[id]) {
          next.push(id);
        }
      });
      S.order = next;
      if (S.selectedId !== null && !S.shapes[S.selectedId]) { S.selectedId = null; }
      ctx.batch = batch;
      changed();
      // The re-base rewrote shapes and `base` under the stack, so earlier snapshots
      // would put pre-rebase copies back over the server's: start the history afresh.
      resetHistory();
      S.updatePanel();
      return [];
    }

    S.add = add;
    S.changed = changed;
    S.conflictsWith = conflictsWith;
    S.rebaseOnto = rebaseOnto;
    S.redo = redo;
    S.remove = remove;
    S.resetHistory = resetHistory;
    S.select = select;
    S.shapeKey = shapeKey;
    S.touch = touch;
    S.undo = undo;
  };
})();
