/* lanscape-atlas topology view (Task 17). Plain ES2017, no build step.
 *
 * Reads the graph from GET {root}/topology/data and writes through the
 * CSRF-protected JSON page endpoints (X-CSRF-Token header):
 *   POST /topology/layout            {"positions": {id: [x, y]}}
 *   POST /topology/links             {a_device_id, b_device_id, kind}
 *   POST /topology/links/{id}/delete
 *   POST /topology/placeholder       {name, type}
 * and searches with GET /topology/search?q= (ranked {device_id, name, type}).
 * The fetch helper, the search combobox and the room colour rule are shared with the
 * floor plan page: atlas-common.js, atlas-http.js and atlas-search.js load first.
 *
 * Live updates: atlas-live.js dispatches `atlas:topology` on <body> when the server says
 * something changed. The page then fetches the graph again and applies it in place
 * (applyGraph): node state, names and rooms are updated, new devices are added and laid
 * out below the rest, forgotten ones removed, and the links diffed. Positions, the
 * selection, the zoom and the open panel stay as they are.
 *
 * Selecting two devices without a pointer: Enter in the search box picks a result and
 * makes it the only selection; Shift+Enter (or the "Add to selection" button, or a
 * Shift-click on a result) adds it to the selection instead, so "Connect selected" is
 * reachable from the keyboard.
 *
 * Z-Wave tab (only when the page has #topo-zwave, i.e. [hubitat] is configured): a second,
 * independent cytoscape instance (window.atlasZwaveCy) for the Hubitat mesh, read from
 * GET {root}/topology/zwave/data. It lays itself out (breadthfirst from the hub), never
 * writes a position (no POST /topology/layout) and shares no element with the network
 * graph, which does not list Z-Wave-only devices.
 *
 * Everything from the server is untrusted: the DOM is built with textContent
 * only (graph labels are drawn on the canvas by Cytoscape, never as HTML).
 * The Cytoscape instance is exposed as window.atlasCy for debugging and tests.
 */
(function () {
  "use strict";

  var Atlas = window.Atlas;
  var host = document.getElementById("topology");
  if (!host || typeof window.cytoscape !== "function") {
    return;
  }
  var ROOT = host.getAttribute("data-root") || "";
  var CSRF = host.getAttribute("data-csrf") || "";
  var SAVE_DELAY_MS = 1000;
  var PLACE_COLOURS = Atlas.PLACE_COLOURS;
  var ZOOM_STEP = 1.25;
  var HOWTO_KEY = "atlas.topology.howto";

  var statusEl = document.getElementById("topo-status");
  var panel = document.getElementById("topo-panel");
  var connectBtn = document.getElementById("topo-connect");
  var addSelBtn = document.getElementById("topo-add-selection");
  var deleteBtn = document.getElementById("topo-delete");
  var cy = null;

  // ------------------------------------------------------------ helpers

  function setStatus(text, isError) {
    statusEl.textContent = text || "";
    statusEl.classList.toggle("error-text", !!isError);
  }

  function cssVar(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function request(method, path, body, keepalive) {
    return Atlas.http.json(method, ROOT + path, { csrf: CSRF, body: body, keepalive: keepalive });
  }

  var isId = Atlas.isId;

  function nodeKey(deviceId) { return "d" + deviceId; }

  function edgeKey(e) { return (e.manual ? "l" : "x") + String(e.id); }

  function nodeLabel(n) {
    var name = typeof n.name === "string" ? n.name.trim() : "";
    return name || "#" + n.id;
  }

  // ----------------------------------------------------------- elements

  function nodeElement(n) {
    var positioned = typeof n.x === "number" && typeof n.y === "number" && isFinite(n.x) && isFinite(n.y);
    var el = {
      group: "nodes",
      data: {
        id: nodeKey(n.id),
        deviceId: n.id,
        label: nodeLabel(n),
        name: typeof n.name === "string" ? n.name : "",
        type: typeof n.type === "string" ? n.type : "",
        online: n.online === true,
        placeholder: n.placeholder === true,
        placeId: isId(n.place_id) ? n.place_id : null,
        // Palette slot; -1 (no place, or a deleted one) keeps the neutral fill.
        placeIdx: Atlas.placeSlot(n.place_id),
        saved: positioned
      },
      // Placeholders (no interfaces) can never be seen online: not dimmed.
      classes: n.online === true || n.placeholder === true ? "" : "offline"
    };
    if (positioned) {
      el.position = { x: n.x, y: n.y };
    }
    return el;
  }

  function edgeElement(e) {
    var kind = e.kind === "wifi" || e.kind === "mesh_backhaul" ? e.kind : "wired";
    return {
      group: "edges",
      data: {
        id: edgeKey(e),
        source: nodeKey(e.source),
        target: nodeKey(e.target),
        kind: kind,
        manual: e.manual === true,
        linkId: e.manual === true ? e.id : null
      }
    };
  }

  function edgeElements(graph, nodeIds) {
    var out = [];
    (graph.edges || []).forEach(function (e) {
      if (!isId(e.source) || !isId(e.target)) { return; }
      if (!nodeIds[e.source] || !nodeIds[e.target]) { return; }
      out.push(edgeElement(e));
    });
    return out;
  }

  // -------------------------------------------------------------- style

  function buildStyle() {
    var c = {
      text: cssVar("--text", "#1d1d1f"),
      bg: cssVar("--bg", "#f7f7f5"),
      surface: cssVar("--surface", "#ffffff"),
      muted: cssVar("--muted", "#6b6b70"),
      accent: cssVar("--accent", "#2f6fdf"),
      online: cssVar("--online", "#2ea043"),
      offline: cssVar("--offline", "#a0a0a6"),
      wired: cssVar("--edge-wired", "#6b6b70"),
      wifi: cssVar("--edge-wifi", "#b5711d"),
      node: cssVar("--node", "#e8eefb")
    };
    var placeRules = [];
    for (var i = 0; i < PLACE_COLOURS; i++) {
      placeRules.push({
        selector: "node[placeIdx = " + i + "]",
        style: { "background-color": cssVar("--place-" + i, c.node) }
      });
    }
    return [
      {
        selector: "node",
        style: {
          "label": "data(label)",
          "width": 22,
          "height": 22,
          "background-color": c.node,
          "border-width": 2,
          "border-color": c.online,
          "color": c.text,
          "font-size": 10,
          "text-valign": "bottom",
          "text-margin-y": 4,
          "text-outline-color": c.bg,
          "text-outline-width": 2,
          "text-max-width": "100px",
          "text-wrap": "ellipsis"
        }
      },
      { selector: 'node[type = "router"]', style: { "shape": "diamond", "width": 34, "height": 34 } },
      { selector: 'node[type = "mesh_node"], node[type = "ap"]', style: { "shape": "hexagon", "width": 28, "height": 28 } },
      { selector: 'node[type = "switch"], node[type = "hub"]', style: { "shape": "round-rectangle", "width": 30, "height": 18 } },
    ].concat(placeRules, [
      { selector: "node.lbl-alt", style: { "text-valign": "top", "text-margin-y": -4 } },
      { selector: "node.offline", style: { "opacity": 0.45, "border-color": c.offline } },
      { selector: "node:selected", style: { "border-color": c.accent, "border-width": 4, "opacity": 1 } },
      {
        selector: "node.pulse",
        style: {
          "border-color": c.accent,
          "border-width": 7,
          "opacity": 1,
          "transition-property": "border-width, border-color",
          "transition-duration": "0.25s"
        }
      },
      {
        selector: "edge",
        style: {
          "width": 1.6,
          "curve-style": "bezier",
          "line-color": c.wired,
          "line-style": "solid"
        }
      },
      { selector: 'edge[kind = "wifi"]', style: { "line-color": c.wifi } },
      { selector: 'edge[kind = "mesh_backhaul"]', style: { "line-color": c.wifi, "width": 3 } },
      { selector: "edge[!manual]", style: { "line-style": "dashed", "line-dash-pattern": [6, 4] } },
      { selector: "edge:selected", style: { "line-color": c.accent, "width": 3.5 } }
    ]);
  }

  // ------------------------------------------------------------- layout

  // Derived (non-manual) edges per device: incoming = clients whose AP it is,
  // outgoing = its own uplink to another AP.
  function apStats(graph) {
    var incoming = {};
    var outgoing = {};
    (graph.edges || []).forEach(function (e) {
      if (e.manual === true || !isId(e.source) || !isId(e.target)) { return; }
      incoming[e.target] = (incoming[e.target] || 0) + 1;
      outgoing[e.source] = (outgoing[e.source] || 0) + 1;
    });
    return { incoming: incoming, outgoing: outgoing };
  }

  function bestBy(nodes, score) {
    var best = null;
    var bestScore = -Infinity;
    nodes.forEach(function (n) {
      var s = score(n);
      if (s > bestScore) { best = n; bestScore = s; }
    });
    return best;
  }

  // Root of each component (Ruling 38): the router; else the top of the AP
  // chain (an AP target with no derived uplink of its own; ties by incoming
  // derived edges, then degree); else the busiest AP target / best-connected node.
  function pickRoots(eles, stats) {
    var roots = cy.collection();
    eles.components().forEach(function (comp) {
      var nodes = comp.nodes();
      var router = nodes.filter(function (n) { return n.data("type") === "router"; });
      if (router.nonempty()) {
        roots = roots.add(router[0]);
        return;
      }
      function inc(n) { return stats.incoming[n.data("deviceId")] || 0; }
      var tops = nodes.filter(function (n) {
        return inc(n) > 0 && !stats.outgoing[n.data("deviceId")];
      });
      var best = tops.nonempty()
        ? bestBy(tops, function (n) { return inc(n) * 10000 + n.degree(false); })
        : bestBy(nodes, function (n) { return inc(n) * 10000 + n.degree(false); });
      if (best) { roots = roots.add(best); }
    });
    return roots;
  }

  // `only` limits it to those nodes (the ones a live update added); by default every
  // node without a saved position.
  function layoutUnpositioned(graph, only) {
    var fresh = only || cy.nodes().filter(function (n) { return !n.data("saved"); });
    if (fresh.empty()) { return; }
    var edges = fresh.connectedEdges().filter(function (e) {
      return fresh.has(e.source()) && fresh.has(e.target());
    });
    var eles = fresh.union(edges);
    var opts = {
      name: "breadthfirst",
      directed: false,
      roots: pickRoots(eles, apStats(graph)),
      spacingFactor: 1.15,
      avoidOverlap: true,
      animate: false,
      fit: false
    };
    var placed = cy.nodes().difference(fresh);
    var width = Math.max(cy.width(), 600);
    if (placed.nonempty()) {
      // Lay new devices out below the saved arrangement instead of on top of it.
      var bb = placed.boundingBox();
      opts.boundingBox = { x1: bb.x1, y1: bb.y2 + 80, w: Math.max(bb.w, width), h: Math.max(300, fresh.length * 8) };
    } else {
      opts.boundingBox = { x1: 0, y1: 0, w: width, h: Math.max(cy.height(), 400) };
    }
    eles.layout(opts).run();
  }

  // Devices sharing a row (same y) alternate their labels above and below,
  // so long names on a wide row do not run into each other.
  function staggerLabels() {
    var rows = {};
    cy.nodes().forEach(function (n) {
      var key = String(Math.round(n.position("y")));
      (rows[key] = rows[key] || []).push(n);
    });
    cy.batch(function () {
      Object.keys(rows).forEach(function (key) {
        var row = rows[key].sort(function (a, b) { return a.position("x") - b.position("x"); });
        row.forEach(function (n, i) { n.toggleClass("lbl-alt", row.length > 1 && i % 2 === 1); });
      });
    });
  }

  // --------------------------------------------------------------- save

  var pending = {};
  var saveTimer = null;

  function queueSave(nodes) {
    nodes.forEach(function (n) { pending[n.id()] = n; });
    // The first drag also pins the auto-laid-out devices, so the picture the
    // user arranged is the one that comes back on reload.
    cy.nodes().forEach(function (n) {
      if (!n.data("saved")) { pending[n.id()] = n; }
    });
    if (saveTimer !== null) { clearTimeout(saveTimer); }
    saveTimer = setTimeout(function () { flushSave(false); }, SAVE_DELAY_MS);
  }

  function flushSave(keepalive) {
    saveTimer = null;
    var positions = {};
    var batch = [];
    Object.keys(pending).forEach(function (key) {
      var n = pending[key];
      if (n.removed()) { return; }
      var p = n.position();
      if (!isFinite(p.x) || !isFinite(p.y)) { return; }
      positions[String(n.data("deviceId"))] = [p.x, p.y];
      batch.push(n);
    });
    pending = {};
    if (!batch.length) { return; }
    request("POST", "/topology/layout", { positions: positions }, keepalive).then(function () {
      batch.forEach(function (n) { n.data("saved", true); });
      setStatus("Layout saved.");
    }).catch(function (err) {
      // Keep the batch so the next save retries it (positions are read at flush time).
      batch.forEach(function (n) {
        if (!pending[n.id()]) { pending[n.id()] = n; }
      });
      setStatus("Could not save layout: " + err.message, true);
    });
  }

  // ------------------------------------------------------------ toolbar

  function selectedNodes() { return cy.nodes(":selected"); }
  function selectedEdges() { return cy.edges(":selected"); }

  function updateButtons() {
    var nodes = selectedNodes();
    var edges = selectedEdges();
    connectBtn.disabled = nodes.length !== 2;
    updateAddSelection();
    var one = edges.length === 1 ? edges[0] : null;
    deleteBtn.disabled = !(one && one.data("manual") === true);
    deleteBtn.title = one && one.data("manual") !== true
      ? "Discovered edges cannot be deleted"
      : "Select a manual link";
  }

  // The one place the page reads the graph: the first load and every later reload
  // (syncEdges below) go through it.
  function fetchGraph() { return request("GET", "/topology/data"); }

  function syncEdges() {
    return fetchGraph().then(function (graph) {
      var ids = {};
      cy.nodes().forEach(function (n) { ids[n.data("deviceId")] = true; });
      cy.batch(function () {
        cy.edges().remove();
        cy.add(edgeElements(graph, ids));
      });
      updateButtons();
    });
  }

  // The three writes below change the graph the live refresh reads. Their requests and
  // the reload that follows count as busy: a refresh never starts meanwhile, and one that
  // began before is dropped, so a device just added is not removed by an older graph.
  var writes = 0;   // writes started, ever
  var writing = 0;  // writes in flight

  function write(method, path, body) {
    writes += 1;
    writing += 1;
    return request(method, path, body);
  }

  function wrote() {
    writing -= 1;
    if (!writing && liveWanted) { refreshLive(); }
  }

  function onConnect() {
    var nodes = selectedNodes();
    if (nodes.length !== 2) { return; }
    var body = {
      a_device_id: nodes[0].data("deviceId"),
      b_device_id: nodes[1].data("deviceId"),
      kind: "wired"
    };
    connectBtn.disabled = true;
    write("POST", "/topology/links", body).then(function () {
      setStatus("Connected " + nodes[0].data("label") + " and " + nodes[1].data("label") + ".");
      return syncEdges();
    }).catch(function (err) {
      setStatus("Could not connect: " + err.message, true);
      updateButtons();
    }).then(wrote);
  }

  function onDelete() {
    var edges = selectedEdges();
    if (edges.length !== 1 || edges[0].data("manual") !== true) { return; }
    var linkId = edges[0].data("linkId");
    if (!isId(linkId)) { return; }
    deleteBtn.disabled = true;
    write("POST", "/topology/links/" + linkId + "/delete").then(function () {
      setStatus("Link deleted.");
      return syncEdges();
    }).catch(function (err) {
      setStatus("Could not delete link: " + err.message, true);
      updateButtons();
    }).then(wrote);
  }

  function onAdd(ev) {
    ev.preventDefault();
    var nameInput = document.getElementById("topo-name");
    var typeSelect = document.getElementById("topo-type");
    var name = nameInput.value.trim();
    var type = typeSelect.value;
    if (!name) {
      setStatus("Give the new device a name.", true);
      nameInput.focus();
      return;
    }
    write("POST", "/topology/placeholder", { name: name, type: type }).then(function (res) {
      if (!res || !isId(res.device_id)) { throw new Error("unexpected response"); }
      var ext = cy.extent();
      var el = nodeElement({
        id: res.device_id, name: name, type: type, online: false, placeholder: true, x: null, y: null
      });
      el.position = { x: (ext.x1 + ext.x2) / 2, y: ext.y1 + (ext.y2 - ext.y1) * 0.15 };
      var node = cy.add(el);
      cy.elements().unselect();
      node.select();
      nameInput.value = "";
      setStatus("Added " + node.data("label") + ".");
      queueSave(node);
      showPanel(node);
    }).catch(function (err) {
      setStatus("Could not add device: " + err.message, true);
    }).then(wrote);
  }

  // -------------------------------------------------------------- panel

  var panelNode = null; // the node the panel shows, for the live refresh

  function showPanel(node) {
    panelNode = node;
    var id = node.data("deviceId");
    document.getElementById("topo-panel-name").textContent = node.data("label");
    document.getElementById("topo-panel-type").textContent = node.data("type") || "—";
    var state = document.getElementById("topo-panel-state");
    var online = node.data("online") === true;
    state.textContent = online ? "online" : node.data("placeholder") ? "placeholder (not monitored)" : "offline";
    state.className = online ? "state online" : "state offline";
    var link = document.getElementById("topo-panel-link");
    link.setAttribute("href", ROOT + "/devices/" + encodeURIComponent(String(id)));
    panel.hidden = false;
  }

  function hidePanel() {
    panelNode = null;
    panel.hidden = true;
  }

  // ---------------------------------------------------- legend and zoom

  // One swatch per place that has at least one node, plus "no place". Place
  // names are untrusted: textContent only.
  function renderPlaceLegend(graph) {
    var box = document.getElementById("topo-places");
    if (!box) { return; }
    while (box.firstChild) { box.removeChild(box.firstChild); }
    var used = {};
    (graph.nodes || []).forEach(function (n) {
      if (isId(n.place_id)) { used[n.place_id] = true; }
    });
    function item(cls, label) {
      var wrap = document.createElement("span");
      wrap.className = "leg-item";
      var sw = document.createElement("span");
      sw.className = "sw-place " + cls;
      sw.setAttribute("aria-hidden", "true");
      var text = document.createElement("span");
      text.className = "leg-name";
      text.textContent = label;
      wrap.appendChild(sw);
      wrap.appendChild(text);
      box.appendChild(wrap);
    }
    (graph.places || []).forEach(function (p) {
      if (!p || !isId(p.id) || !used[p.id]) { return; }
      var name = typeof p.name === "string" && p.name.trim() ? p.name : "#" + p.id;
      item("p" + Atlas.placeSlot(p.id), name);
    });
    item("none", "no place");
  }

  // Zoom about the centre of the view, clamped to the zoom limits. A no-op at a limit.
  function zoomBy(factor, inst) {
    var g = inst || cy;
    if (!g) { return; }
    var next = Math.min(g.maxZoom(), Math.max(g.minZoom(), g.zoom() * factor));
    if (next === g.zoom()) { return; }
    g.zoom({ level: next, renderedPosition: { x: g.width() / 2, y: g.height() / 2 } });
  }

  function onZoomKey(ev, inst) {
    if (ev.ctrlKey || ev.metaKey || ev.altKey) { return; }
    if (ev.key === "+" || ev.key === "=") {
      ev.preventDefault();
      zoomBy(ZOOM_STEP, inst);
    } else if (ev.key === "-" || ev.key === "_") {
      ev.preventDefault();
      zoomBy(1 / ZOOM_STEP, inst);
    }
  }

  // ------------------------------------------------------------- how-to

  function initHowTo() {
    var box = document.getElementById("topo-howto");
    if (!box) { return; }
    try {
      // Open unless the visitor closed it before; storage may be unavailable.
      if (window.localStorage.getItem(HOWTO_KEY) === "closed") { box.open = false; }
    } catch (e) { /* default: open */ }
    box.addEventListener("toggle", function () {
      try {
        window.localStorage.setItem(HOWTO_KEY, box.open ? "open" : "closed");
      } catch (e) { /* ignore */ }
    });
  }

  // ------------------------------------------------------------- search

  var searchInput = document.getElementById("topo-search");
  var searchList = document.getElementById("topo-search-list");
  var searchBox = null;
  // The device the "Add to selection" button acts on: the highlighted result, else the
  // top one, else the last one picked. Cleared when the query changes.
  var searchCandidate = null;

  function setCandidate(deviceId) {
    searchCandidate = isId(deviceId) ? deviceId : null;
    updateAddSelection();
  }

  function updateAddSelection() {
    if (!addSelBtn) { return; }
    var node = cy && searchCandidate !== null ? cy.getElementById(nodeKey(searchCandidate)) : null;
    addSelBtn.disabled = !(node && node.nonempty() && !node.selected());
  }

  // add: keep what is already selected and add this device to it (Shift+Enter).
  function pickResult(deviceId, add) {
    searchBox.close();
    if (!cy) { return; }
    var node = cy.getElementById(nodeKey(deviceId));
    if (node.empty()) {
      setStatus("That device is not on the graph.", true);
      return;
    }
    searchInput.value = node.data("label");
    if (add) {
      cy.edges(":selected").unselect();  // Connect and Delete act on one kind at a time
    } else {
      cy.elements().unselect();
    }
    node.select();
    showPanel(node);
    setCandidate(deviceId);
    var count = selectedNodes().length;
    setStatus(
      (add ? "Added " : "Selected ") + node.data("label") + (add ? " to the selection" : "") + ". " +
      count + (count === 1 ? " device" : " devices") + " selected" +
      (count === 2 ? ": Connect selected is ready." : ".")
    );
    // Pan explicitly: `center: {eles}` would centre the node's box including its label.
    var zoom = Math.min(cy.maxZoom(), Math.max(cy.zoom(), 1.5));
    var pos = node.position();
    cy.animate(
      { zoom: zoom, pan: { x: cy.width() / 2 - pos.x * zoom, y: cy.height() / 2 - pos.y * zoom } },
      { duration: 300 }
    );
    node.addClass("pulse");
    setTimeout(function () { node.removeClass("pulse"); }, 1000);
  }

  function initSearch() {
    if (!searchInput || !searchList) { return; }
    searchBox = Atlas.combobox({
      input: searchInput,
      list: searchList,
      idPrefix: "topo-search-opt-",
      search: function (q) { return request("GET", "/topology/search?q=" + encodeURIComponent(q)); },
      option: function (r) {
        if (!isId(r.device_id)) { return null; }
        return {
          name: typeof r.name === "string" && r.name.trim() ? r.name : "#" + r.device_id,
          tag: typeof r.type === "string" ? r.type : "",
          attrs: { "data-device-id": r.device_id },
          value: r.device_id
        };
      },
      onPick: function (deviceId, ev) { pickResult(deviceId, ev.shiftKey); },
      onActive: setCandidate,
      onResults: setCandidate,
      onInput: function () { setCandidate(null); },
      onError: function (err) { setStatus("Search failed: " + err.message, true); }
    });
  }

  // ------------------------------------------------------------ live update

  // Bring the drawn graph in line with a freshly fetched one without redrawing it.
  // Returns true when a device or link was added or removed.
  function applyGraph(graph) {
    var want = {};
    var wanted = [];
    (graph.nodes || []).forEach(function (n) {
      if (!isId(n.id) || want[n.id]) { return; }
      want[n.id] = true;
      wanted.push(n);
    });
    var changed = false;
    var added = cy.collection();
    cy.batch(function () {
      cy.nodes().forEach(function (node) {
        if (!want[node.data("deviceId")]) {
          node.remove();
          changed = true;
        }
      });
      wanted.forEach(function (n) {
        var el = nodeElement(n);
        var node = cy.getElementById(el.data.id);
        if (node.empty()) {
          added = added.union(cy.add(el));
          changed = true;
          return;
        }
        // Everything but where it is: a drag in this tab (or its unsaved position) wins.
        delete el.data.saved;
        node.data(el.data);
        node.toggleClass("offline", el.classes === "offline"); // not lbl-alt or pulse
      });
      var edges = {};
      edgeElements(graph, want).forEach(function (el) { edges[el.data.id] = el; });
      cy.edges().forEach(function (edge) {
        if (!edges[edge.id()]) {
          edge.remove();
          changed = true;
        }
      });
      Object.keys(edges).forEach(function (id) {
        var edge = cy.getElementById(id);
        if (edge.empty()) {
          cy.add(edges[id]);
          changed = true;
        } else {
          edge.data("kind", edges[id].data.kind);
        }
      });
    });
    var fresh = added.filter(function (n) { return !n.data("saved"); });
    if (fresh.nonempty()) {
      layoutUnpositioned(graph, fresh);
      staggerLabels();
    }
    renderPlaceLegend(graph);
    if (panelNode) {
      if (panelNode.removed()) { hidePanel(); } else if (!panel.hidden) { showPanel(panelNode); }
    }
    updateButtons();
    return changed;
  }

  var liveWanted = false;   // a refresh was asked for while one could not run
  var liveRunning = false;

  function refreshLive() {
    if (!cy) { return; }
    if (writing || liveRunning) {
      liveWanted = true;
      return;
    }
    liveWanted = false;
    liveRunning = true;
    var seen = writes;
    fetchGraph().then(function (graph) {
      if (seen !== writes || writing) {
        liveWanted = true; // a write of ours may be missing from this graph: ask again
        return;
      }
      if (applyGraph(graph)) {
        setStatus(cy.nodes().length + " devices, " + cy.edges().length + " links.");
      }
    }).catch(function () {
      // The next event, or a reload, brings it up to date; nothing to tell the user.
    }).then(function () {
      liveRunning = false;
      if (liveWanted && !writing) { refreshLive(); }
    });
  }

  document.addEventListener("atlas:topology", refreshLive);

  // ------------------------------------------------------------ Z-Wave tab

  var zwHost = document.getElementById("topo-zwave");
  var zcy = null;          // the mesh graph, created the first time the tab is shown
  var zwSignature = "";    // the JSON last drawn, to skip a redraw when nothing changed
  var zwLoading = false;
  var zwAgain = false;     // an update arrived while a fetch was running

  function zwStatus(text, isError) {
    var el = document.getElementById("zw-status");
    el.textContent = text || "";
    el.classList.toggle("error-text", !!isError);
  }

  // Hubitat shows node ids in hex; Atlas shows decimal and keeps the hex for the tooltip.
  function zwHex(nodeId) {
    var h = nodeId.toString(16).toUpperCase();
    return "0x" + (h.length < 2 ? "0" + h : h);
  }

  function zwLabel(n) {
    var name = typeof n.name === "string" && n.name.trim() ? n.name.trim() : "Node " + n.node_id;
    if (n.state === "ghost") { return name + "\nno Hubitat device"; }
    var text = name === "Node " + n.node_id ? name : name + " (" + n.node_id + ")";
    if (n.relays > 0) { text += "\nrelays " + n.relays; }
    return text;
  }

  function zwNodeElement(n) {
    var state = n.state === "hub" || n.state === "ok" || n.state === "ghost" ? n.state : "failed";
    var classes = [state];
    if (n.relays > 0) { classes.push("relay"); }
    return {
      group: "nodes",
      data: {
        id: n.key,
        label: zwLabel(n),
        name: typeof n.name === "string" ? n.name : "",
        nodeId: n.node_id,
        deviceId: isId(n.device_id) ? n.device_id : null,
        state: state,
        rawState: typeof n.raw_state === "string" ? n.raw_state : "",
        rssi: typeof n.rssi_db === "number" ? n.rssi_db : null,
        per: typeof n.per === "number" ? n.per : null,
        relays: n.relays > 0 ? n.relays : 0
      },
      classes: classes.join(" ")
    };
  }

  function zwElements(mesh) {
    var keys = {};
    var els = [];
    (mesh.nodes || []).forEach(function (n) {
      if (!n || typeof n.key !== "string" || keys[n.key] || !isFinite(n.node_id)) { return; }
      keys[n.key] = true;
      els.push(zwNodeElement(n));
    });
    var hops = (mesh.hops || []).filter(function (h) {
      return h && keys[h.a] && keys[h.b] && h.a !== h.b && h.count > 0;
    });
    var top = hops.reduce(function (m, h) { return Math.max(m, h.count); }, 1);
    hops.forEach(function (h) {
      // 1.5 px for a hop one device uses, up to 7 px for the busiest.
      var width = top > 1 ? 1.5 + 5.5 * (h.count - 1) / (top - 1) : 2.5;
      els.push({
        group: "edges",
        data: { id: h.a + ">" + h.b, source: h.a, target: h.b, count: h.count, width: width, weak: h.weak === true },
        classes: h.weak === true ? "weak dashed" : ""
      });
    });
    return els;
  }

  function zwStyle() {
    var c = {
      text: cssVar("--text", "#1d1d1f"),
      bg: cssVar("--bg", "#f7f7f5"),
      muted: cssVar("--muted", "#6b6b70"),
      accent: cssVar("--accent", "#2f6fdf"),
      online: cssVar("--online", "#2ea043"),
      offline: cssVar("--offline", "#a0a0a6"),
      danger: cssVar("--danger", "#cf222e"),
      dangerBg: cssVar("--danger-bg", "#ffebe9"),
      wired: cssVar("--edge-wired", "#6b6b70"),
      weak: cssVar("--edge-wifi", "#b5711d"),
      node: cssVar("--node", "#e8eefb")
    };
    return [
      {
        selector: "node",
        style: {
          "label": "data(label)",
          "width": 24,
          "height": 24,
          "background-color": c.node,
          "border-width": 2,
          "border-color": c.online,
          "color": c.text,
          "font-size": 10,
          "text-valign": "bottom",
          "text-margin-y": 4,
          "text-outline-color": c.bg,
          "text-outline-width": 2,
          "text-wrap": "wrap",
          "text-max-width": "110px"
        }
      },
      { selector: "node.hub", style: { "shape": "diamond", "width": 38, "height": 38 } },
      { selector: "node.relay", style: { "shape": "hexagon", "width": 32, "height": 32 } },
      { selector: "node.failed", style: { "opacity": 0.6, "border-color": c.offline, "border-style": "dashed" } },
      {
        selector: "node.ghost",
        style: {
          "background-color": c.dangerBg,
          "border-color": c.danger,
          "color": c.danger,
          "border-style": "dashed"
        }
      },
      {
        selector: "edge",
        style: {
          "width": "data(width)",
          "curve-style": "bezier",
          "line-color": c.wired,
          "target-arrow-color": c.wired,
          "target-arrow-shape": "triangle",
          "arrow-scale": 0.8,
          "line-style": "solid"
        }
      },
      {
        selector: "edge.weak",
        style: {
          "line-color": c.weak,
          "target-arrow-color": c.weak,
          "line-style": "dashed",
          "line-dash-pattern": [6, 4]
        }
      },
      { selector: ".dim", style: { "opacity": 0.15 } },
      { selector: "node.route", style: { "border-color": c.accent, "border-width": 3 } },
      { selector: "node.dep", style: { "border-color": c.accent, "border-width": 3, "border-style": "solid" } },
      { selector: "edge.hl", style: { "line-color": c.accent, "target-arrow-color": c.accent } },
      { selector: "node:selected", style: { "border-color": c.accent, "border-width": 5, "opacity": 1 } }
    ];
  }

  // Selecting a node lights up what it depends on (the hops back to the hub) and everything
  // that routes through it. The mesh JSON has hops, not each device's own route, so these are
  // the nodes reachable backwards and forwards along the hops: exact for a mesh where each
  // node is reached one way, and a superset when two routes reach a node by different paths.
  function zwHighlight() {
    zcy.elements().removeClass("hl dim route dep");
    var sel = zcy.nodes(":selected");
    if (sel.empty()) {
      zwHidePanel();
      return;
    }
    var node = sel[0];
    var route = node.predecessors();
    var deps = node.successors();
    var on = node.union(route).union(deps);
    zcy.elements().not(on).addClass("dim");
    on.addClass("hl");
    route.nodes().addClass("route");
    deps.nodes().addClass("dep");
    zwShowPanel(node, deps.nodes());
  }

  function zwShowPanel(node, deps) {
    var d = node.data();
    document.getElementById("zw-panel-name").textContent = d.name || "Node " + d.nodeId;
    document.getElementById("zw-panel-node").textContent = d.nodeId + " (" + zwHex(d.nodeId) + ")";
    var state = d.state === "hub" ? "hub" : d.state === "ghost" ? "no Hubitat device"
      : d.state === "ok" ? "OK" : d.rawState || "not OK";
    document.getElementById("zw-panel-state").textContent = state;
    var signal = [];
    if (d.rssi !== null) { signal.push(d.rssi + " dB"); }
    if (d.per !== null && d.per > 0) { signal.push(d.per + " packet errors"); }
    document.getElementById("zw-panel-signal").textContent = signal.length ? signal.join(", ") : "unknown";
    document.getElementById("zw-panel-relays").textContent = d.relays > 0 ? "relays " + d.relays : "none";
    var n = deps.length;
    document.getElementById("zw-panel-carries").textContent =
      n === 0 ? "nothing" : n + (n === 1 ? " node" : " nodes");
    var link = document.getElementById("zw-panel-link");
    if (d.deviceId !== null) {
      link.setAttribute("href", ROOT + "/devices/" + encodeURIComponent(String(d.deviceId)));
      link.hidden = false;
    } else {
      link.hidden = true;
    }
    document.getElementById("zw-panel").hidden = false;
  }

  function zwHidePanel() { document.getElementById("zw-panel").hidden = true; }

  // A tooltip beside the pointer: the decimal node id with Hubitat's hex, and the state.
  function zwShowTip(ev) {
    var tip = document.getElementById("zw-tip");
    var d = ev.target.data();
    var lines = ["Node " + d.nodeId + " (Hubitat hex " + zwHex(d.nodeId) + ")"];
    if (d.state === "ghost") { lines.push("no Hubitat device"); }
    else if (d.state === "failed") { lines.push("state: " + (d.rawState || "not OK")); }
    tip.textContent = lines.join(", ");
    var p = ev.renderedPosition;
    tip.style.left = Math.round(p.x + 14) + "px";
    tip.style.top = Math.round(p.y + 14) + "px";
    tip.hidden = false;
  }

  function zwHideTip() { document.getElementById("zw-tip").hidden = true; }

  function zwLayout() {
    var hub = zcy.getElementById("hub");
    zcy.layout({
      name: "breadthfirst",
      roots: hub.nonempty() ? hub : undefined,
      directed: true,
      spacingFactor: 1.25,
      avoidOverlap: true,
      animate: false,
      fit: false
    }).run();
  }

  // Draw the mesh: build the graph the first time, then replace its elements only when the
  // data changed (a poll that changes nothing leaves the picture and the selection alone).
  function zwApply(mesh) {
    var signature = JSON.stringify(mesh);
    if (zcy && signature === zwSignature) { return; }
    zwSignature = signature;
    var els = zwElements(mesh);
    var first = zcy === null;
    var picked = first ? null : zcy.nodes(":selected");
    var keep = picked && picked.nonempty() ? picked[0].id() : "";
    if (first) {
      zcy = window.cytoscape({
        container: document.getElementById("cy-zwave"),
        elements: els,
        style: zwStyle(),
        layout: { name: "preset" },
        boxSelectionEnabled: false,
        wheelSensitivity: 0.3,
        minZoom: 0.1,
        maxZoom: 4
      });
      window.atlasZwaveCy = zcy;
      zcy.on("select unselect", "node", zwHighlight);
      zcy.on("tap", function (ev) { if (ev.target === zcy) { zcy.elements().unselect(); } });
      zcy.on("mouseover", "node", zwShowTip);
      zcy.on("mouseout", "node", zwHideTip);
      zcy.on("drag pan zoom", zwHideTip);
      var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
      if (mq && mq.addEventListener) {
        mq.addEventListener("change", function () { zcy.style(zwStyle()); });
      }
    } else {
      zcy.batch(function () {
        zcy.elements().remove();
        zcy.add(els);
      });
    }
    zwLayout();
    if (first) { zcy.fit(undefined, 30); }
    if (keep) {
      var again = zcy.getElementById(keep);
      if (again.nonempty()) { again.select(); }
    }
    zwHighlight();
    var nodes = zcy.nodes();
    var ghosts = nodes.filter(".ghost").length;
    var weak = zcy.edges(".weak").length;
    var left = (mesh.left || []).length;
    zwStatus(
      (nodes.length - 1 - ghosts) + " devices, " + zcy.edges().length + " hops, " + weak + " weak, " +
      ghosts + (ghosts === 1 ? " ghost" : " ghosts") +
      (left ? ", " + left + (left === 1 ? " device has" : " devices have") + " left the mesh" : "") + "."
    );
  }

  function refreshZwave() {
    if (zwLoading) {
      zwAgain = true;
      return;
    }
    zwLoading = true;
    zwAgain = false;
    request("GET", "/topology/zwave/data").then(zwApply).catch(function (err) {
      zwStatus("Could not load the Z-Wave mesh: " + err.message, true);
    }).then(function () {
      zwLoading = false;
      if (zwAgain) { refreshZwave(); }
    });
  }

  function showTab(name) {
    var zwave = name === "zwave";
    document.getElementById("topo-network").hidden = zwave;
    zwHost.hidden = !zwave;
    [["network", !zwave], ["zwave", zwave]].forEach(function (t) {
      var tab = document.getElementById("topo-tab-" + t[0]);
      tab.setAttribute("aria-selected", t[1] ? "true" : "false");
      tab.tabIndex = t[1] ? 0 : -1;
    });
    // A graph drawn while its tab was hidden has no size: measure it again once shown.
    if (zwave) {
      refreshZwave();
      if (zcy) { zcy.resize(); }
    } else if (cy) {
      cy.resize();
    }
  }

  function initZwave() {
    var tabs = [document.getElementById("topo-tab-network"), document.getElementById("topo-tab-zwave")];
    tabs.forEach(function (tab, i) {
      tab.addEventListener("click", function () { showTab(i === 1 ? "zwave" : "network"); });
      tab.addEventListener("keydown", function (ev) {
        if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") { return; }
        ev.preventDefault();
        var other = tabs[1 - i];
        other.focus();
        showTab(i === 0 ? "zwave" : "network");
      });
    });
    document.getElementById("zw-fit").addEventListener("click", function () {
      if (zcy) { zcy.fit(undefined, 30); }
    });
    document.getElementById("zw-zoom-in").addEventListener("click", function () { zoomBy(ZOOM_STEP, zcy); });
    document.getElementById("zw-zoom-out").addEventListener("click", function () { zoomBy(1 / ZOOM_STEP, zcy); });
    document.getElementById("cy-zwave").addEventListener("keydown", function (ev) { onZoomKey(ev, zcy); });
    // The same event the network graph listens to: bring a drawn mesh up to date.
    document.addEventListener("atlas:topology", function () { if (zcy) { refreshZwave(); } });
  }

  // --------------------------------------------------------------- init

  function init(graph) {
    var nodeIds = {};
    var nodes = [];
    (graph.nodes || []).forEach(function (n) {
      if (!isId(n.id) || nodeIds[n.id]) { return; }
      nodeIds[n.id] = true;
      nodes.push(nodeElement(n));
    });
    cy = window.cytoscape({
      container: document.getElementById("cy"),
      elements: nodes.concat(edgeElements(graph, nodeIds)),
      style: buildStyle(),
      layout: { name: "preset", fit: false },
      boxSelectionEnabled: true,
      wheelSensitivity: 0.3,
      minZoom: 0.1,
      maxZoom: 4
    });
    window.atlasCy = cy;
    renderPlaceLegend(graph);
    layoutUnpositioned(graph);
    staggerLabels();
    cy.fit(undefined, 30);

    cy.on("dragfree", "node", function (ev) { queueSave(ev.target); });
    cy.on("select unselect add remove", updateButtons);
    cy.on("tap", "node", function (ev) { showPanel(ev.target); });
    cy.on("tap", function (ev) {
      if (ev.target === cy) {
        cy.elements().unselect();
        hidePanel();
      }
    });
    updateButtons();

    var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    if (mq && mq.addEventListener) {
      mq.addEventListener("change", function () { cy.style(buildStyle()); });
    }
    setStatus(cy.nodes().length + " devices, " + cy.edges().length + " links.");
  }

  connectBtn.addEventListener("click", onConnect);
  deleteBtn.addEventListener("click", onDelete);
  if (addSelBtn) {
    addSelBtn.addEventListener("click", function () {
      if (searchCandidate === null) { return; }
      pickResult(searchCandidate, true);
      // The button is now disabled: carry on at the next step, Connect, when it is ready.
      (connectBtn.disabled ? searchInput : connectBtn).focus();
    });
  }
  document.getElementById("topo-fit").addEventListener("click", function () {
    if (cy) { cy.fit(undefined, 30); }
  });
  document.getElementById("topo-zoom-in").addEventListener("click", function () { zoomBy(ZOOM_STEP); });
  document.getElementById("topo-zoom-out").addEventListener("click", function () { zoomBy(1 / ZOOM_STEP); });
  document.getElementById("cy").addEventListener("keydown", function (ev) { onZoomKey(ev, cy); });
  document.getElementById("topo-add").addEventListener("submit", onAdd);
  initHowTo();
  initSearch();
  if (zwHost) { initZwave(); }
  window.addEventListener("beforeunload", function () {
    if (saveTimer !== null) {
      clearTimeout(saveTimer);
      flushSave(true);
    }
  });

  fetchGraph().then(init).catch(function (err) {
    setStatus("Could not load the topology: " + err.message, true);
  });
})();
