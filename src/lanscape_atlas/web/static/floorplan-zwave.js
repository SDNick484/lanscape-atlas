/* lanscape-atlas floor plan: the Z-Wave route layer (Phase 5). Plain ES2017, no libraries,
 * no build step. Loaded after floorplan.js, and only when [hubitat] is configured (the
 * template adds the toggle, the legend and this script together).
 *
 * The layer is a read-only picture. Nothing here writes to the plan or to a device: it
 * draws the hops of the Hubitat mesh (GET {root}/topology/zwave/data, the same JSON as
 * /api/v1/zwave/mesh) as lines between the places devices already are on the plan.
 *
 * Where a device is drawn: its marker on the plan (so a point dragged but not yet saved
 * is followed), else the centroid of its room's outline (a device in a room with no
 * point yet), else nowhere. Devices that cannot be drawn are counted in the legend, and
 * a hop with an end that cannot be drawn is not drawn. The room centroid is the mean of
 * the outline's corners, the same point the room's name is drawn at.
 *
 * Line width follows the number of routes through a hop (`count`); a weak hop is amber and
 * dashed (colours and dashes are classes in app.css, so no inline style is needed).
 * Selecting a device marker lights up its route back to the hub and every node that routes
 * through it. The mesh JSON has hops, not each device's own route, so these are the nodes
 * reachable backwards and forwards along the hops (as on the Topology page's Z-Wave tab).
 * The selection is read from floorplan.js's own `selected` class on the marker, so a
 * click, the keyboard and the search box all work without this file knowing about them.
 *
 * The layer sits in <svg id="plan-svg"> as one <g>, just under the device markers.
 * floorplan.js clears and redraws the whole svg, so a MutationObserver puts the layer back
 * and redraws it after every change to the markers, the rooms or the zoom. Everything in
 * the mesh JSON is untrusted: the DOM is built with createElementNS and textContent only.
 */
(function () {
  "use strict";

  var app = document.getElementById("fp-app");
  var toggle = document.getElementById("zwave-toggle");
  var svg = document.getElementById("plan-svg");
  var stage = document.getElementById("floorplan");
  var legend = document.getElementById("zw-legend");
  var countEl = document.getElementById("zw-count");
  var noteEl = document.getElementById("zw-note");
  var Atlas = window.Atlas;
  if (!app || !toggle || !svg || !stage || !legend || !countEl || !noteEl || !Atlas || !Atlas.http) {
    return;
  }
  var ROOT = app.getAttribute("data-root") || "";
  var SVGNS = "http://www.w3.org/2000/svg";
  var WIDTHS = 6; // line widths app.css defines (.zw-w1 to .zw-w6)

  var mesh = null;         // the last mesh JSON
  var on = false;
  var group = null;        // <g class="fp-zwave">
  var loading = false;
  var again = false;       // an update arrived while a fetch was running
  var queued = false;      // a redraw is scheduled
  var observer = null;

  function svgEl(tag, attrs) {
    var el = document.createElementNS(SVGNS, tag);
    Object.keys(attrs).forEach(function (k) { el.setAttribute(k, String(attrs[k])); });
    return el;
  }

  function num(v) { return typeof v === "number" && isFinite(v) ? v : null; }

  // ---------------------------------------------------------------- mesh data

  // The nodes by key and the hops that join two known nodes, from untrusted JSON.
  function cleanMesh(raw) {
    var nodes = {};
    var hops = [];
    if (!raw || !Array.isArray(raw.nodes) || !Array.isArray(raw.hops)) {
      return null;
    }
    raw.nodes.forEach(function (n) {
      if (n && typeof n.key === "string" && !nodes[n.key]) { nodes[n.key] = n; }
    });
    raw.hops.forEach(function (h) {
      if (h && nodes[h.a] && nodes[h.b] && h.a !== h.b && num(h.count) !== null && h.count > 0) {
        hops.push({ a: h.a, b: h.b, count: h.count, weak: h.weak === true });
      }
    });
    return { nodes: nodes, hops: hops, hubDevice: num(raw.hub_device_id) };
  }

  // Keys reachable from `key` following the hops backwards (toward the hub) or forwards.
  function reach(hops, key, forward) {
    var seen = {};
    var todo = [key];
    while (todo.length) {
      var at = todo.pop();
      hops.forEach(function (h) {
        var from = forward ? h.a : h.b;
        var to = forward ? h.b : h.a;
        if (from === at && !seen[to] && to !== key) {
          seen[to] = true;
          todo.push(to);
        }
      });
    }
    return seen;
  }

  // ------------------------------------------------------------ plan geometry

  function unit() { return parseFloat(svg.getAttribute("data-unit")) || 1; }

  function zoom() { return parseFloat(stage.getAttribute("data-zoom")) || 1; }

  // Markers on the plan, by device id: [x, y] in plan pixels (the svg's own space).
  function markerPoints() {
    var out = {};
    var els = svg.querySelectorAll("circle.fp-dev[data-device-id]");
    for (var i = 0; i < els.length; i += 1) {
      var x = parseFloat(els[i].getAttribute("cx"));
      var y = parseFloat(els[i].getAttribute("cy"));
      if (isFinite(x) && isFinite(y)) { out[els[i].getAttribute("data-device-id")] = [x, y]; }
    }
    return out;
  }

  // Room outlines drawn by floorplan.js, by place id: the mean of the corners.
  function roomCentroids() {
    var out = {};
    var els = svg.querySelectorAll("polygon.fp-room[data-room-id]");
    for (var i = 0; i < els.length; i += 1) {
      var pts = (els[i].getAttribute("points") || "").trim().split(/\s+/);
      var sx = 0, sy = 0, n = 0;
      pts.forEach(function (p) {
        var xy = p.split(",");
        var x = parseFloat(xy[0]), y = parseFloat(xy[1]);
        if (isFinite(x) && isFinite(y)) { sx += x; sy += y; n += 1; }
      });
      if (n >= 3) { out[els[i].getAttribute("data-room-id")] = [sx / n, sy / n]; }
    }
    return out;
  }

  // The device whose marker is selected on the plan (floorplan.js sets the class).
  function selectedDevice() {
    var el = svg.querySelector("circle.fp-dev.selected[data-device-id]");
    return el ? el.getAttribute("data-device-id") : null;
  }

  function locate(node, markers, rooms) {
    var id = num(node.device_id);
    if (id !== null && markers[String(id)]) { return markers[String(id)]; }
    var place = num(node.place_id);
    if (id !== null || node.key === "hub") {
      return place !== null && rooms[String(place)] ? rooms[String(place)] : null;
    }
    return null;
  }

  // The graph key of the selected marker's device: the hub, or a device node.
  function keyOf(m, deviceId) {
    if (deviceId === null) { return null; }
    var id = parseInt(deviceId, 10);
    if (m.hubDevice !== null && id === m.hubDevice && m.nodes.hub) { return "hub"; }
    return m.nodes["dev:" + id] ? "dev:" + id : null;
  }

  // ------------------------------------------------------------------ drawing

  function widthClass(count, top) {
    var step = top > 1 ? Math.round((WIDTHS - 1) * (count - 1) / (top - 1)) : 2;
    return "zw-w" + (1 + step);
  }

  function clear(el) {
    while (el.firstChild) { el.removeChild(el.firstChild); }
  }

  function ensureGroup() {
    if (!group) { group = svgEl("g", { "class": "fp-zwave", "aria-hidden": "true" }); }
    if (group.parentNode !== svg) {
      var devices = svg.querySelector("g.fp-devices");
      svg.insertBefore(group, devices);  // null appends
    }
    return group;
  }

  function removeGroup() {
    if (group && group.parentNode) { group.parentNode.removeChild(group); }
  }

  function describe(unplaced, hubOff) {
    var text = unplaced === 0
      ? "Every Z-Wave device is on the plan."
      : unplaced + " Z-Wave device" + (unplaced === 1 ? "" : "s") + " not on the plan.";
    if (hubOff) { text += " The Hubitat hub is not on the plan, so its hops are not drawn."; }
    countEl.textContent = text;
  }

  function draw() {
    queued = false;
    if (observer) { observer.disconnect(); }
    try {
      if (!on || !mesh) {
        removeGroup();
        return;
      }
      var g = ensureGroup();
      clear(g);
      var markers = markerPoints();
      var rooms = roomCentroids();
      var at = {};
      var unplaced = 0;
      Object.keys(mesh.nodes).forEach(function (key) {
        var n = mesh.nodes[key];
        at[key] = locate(n, markers, rooms);
        if (!at[key] && key.indexOf("dev:") === 0) { unplaced += 1; }
      });
      describe(unplaced, !at.hub);

      var sel = keyOf(mesh, selectedDevice());
      var route = sel ? reach(mesh.hops, sel, false) : {};
      var deps = sel ? reach(mesh.hops, sel, true) : {};
      if (sel) { route[sel] = true; deps[sel] = true; }
      var top = mesh.hops.reduce(function (m, h) { return Math.max(m, h.count); }, 1);

      mesh.hops.forEach(function (h) {
        var a = at[h.a], b = at[h.b];
        if (!a || !b) { return; }
        var cls = "zw-hop " + widthClass(h.count, top) + (h.weak ? " zw-weak" : "");
        if (sel) {
          var lit = (route[h.a] && route[h.b]) || (deps[h.a] && deps[h.b]);
          cls += lit ? " zw-on" : " zw-dim";
        }
        g.appendChild(svgEl("line", {
          "class": cls,
          "data-a": h.a,
          "data-b": h.b,
          "data-count": h.count,
          x1: a[0].toFixed(2), y1: a[1].toFixed(2), x2: b[0].toFixed(2), y2: b[1].toFixed(2),
        }));
      });

      if (sel) {
        var r = (unit() * 1.7 / zoom()).toFixed(3);
        Object.keys(at).forEach(function (key) {
          if (!at[key] || (!route[key] && !deps[key])) { return; }
          var kind = key === sel ? "zw-sel" : route[key] ? "zw-route" : "zw-dep";
          g.appendChild(svgEl("circle", {
            "class": "zw-ring " + kind,
            "data-key": key,
            cx: at[key][0].toFixed(2), cy: at[key][1].toFixed(2), r: r,
          }));
        });
      }
    } finally {
      if (on) { watch(); }
    }
  }

  function schedule() {
    if (!queued && on) {
      queued = true;
      window.requestAnimationFrame(draw);
    }
  }

  // floorplan.js redraws the whole svg (the layer goes with it), drags a marker by its
  // cx and cy, and marks the selection with a class; the stage's data-zoom follows a zoom.
  function watch() {
    if (!observer) { observer = new MutationObserver(schedule); }
    observer.observe(svg, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["class", "cx", "cy", "points"],
    });
    observer.observe(stage, { attributes: true, attributeFilter: ["data-zoom"] });
  }

  // ------------------------------------------------------------------- loading

  function note(text) { noteEl.textContent = text || ""; }

  function load() {
    if (loading) {
      again = true;
      return;
    }
    loading = true;
    again = false;
    Atlas.http.json("GET", ROOT + "/topology/zwave/data")
      .then(function (raw) {
        var m = cleanMesh(raw);
        if (!m) { throw new Error("unexpected answer"); }
        mesh = m;
        note("");
        draw();
      })
      .catch(function (err) {
        note("Could not load the Z-Wave mesh: " + (err && err.message ? err.message : "failed") + ".");
      })
      .then(function () {
        loading = false;
        if (again && on) { load(); }
      });
  }

  function setOn(next) {
    on = next;
    legend.hidden = !on;
    if (on) {
      load();
    } else {
      queued = false;
      draw();  // removes the layer and leaves the observer disconnected
      note("");
    }
  }

  toggle.addEventListener("change", function () { setOn(toggle.checked); });
  // The server says something changed: Z-Wave routes, or a device placed or moved.
  function refresh() { if (on) { load(); } }
  document.addEventListener("atlas:topology", refresh);
  document.addEventListener("atlas:floorplan", refresh);

  // A reload can restore a ticked box: start in step with it.
  if (toggle.checked) { setOn(true); }
})();
