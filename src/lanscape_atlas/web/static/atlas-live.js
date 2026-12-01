/* lanscape-atlas: live updates (plain ES2017, no libraries, no build step). Loaded by
 * every page (base.html, `defer`) and opens one EventSource to {root}/events, a stream
 * of bare names with no data: devices, topology, floorplan and find (events_stream.py).
 *
 * A name becomes a DOM event, `atlas:devices` and so on, dispatched on <body> (it
 * bubbles to document). The htmx lists listen for it in hx-trigger
 * ("atlas:devices from:body, every 60s"); topology.js and floorplan.js add their own
 * listeners and fetch again what they already fetch. Several names in a burst (a scan
 * adding a dozen devices) become one event per name, 250 ms after the first.
 *
 * Nothing breaks without the stream: the pages still load, and the htmx lists fall back
 * to their slow poll. After the stream drops and comes back a change may have been
 * missed, so every name fires once on the re-open. When the server refuses it outright
 * (503 when it has too many clients, 421 for a Host that is not allowed) the browser
 * gives up, so this retries with a doubling delay up to a minute.
 *
 * Exposes Atlas.live.state(): "open", "connecting", "closed" or "off" (no EventSource,
 * or no URL on <body data-events>). Same origin only; nothing from the stream is used
 * but its event name.
 */
(function () {
  "use strict";

  var Atlas = (window.Atlas = window.Atlas || {});
  var NAMES = ["devices", "topology", "floorplan", "find"];
  var DEBOUNCE_MS = 250;
  var RETRY_MIN_MS = 5000;
  var RETRY_MAX_MS = 60000;

  var source = null;
  var timers = {};
  var delay = RETRY_MIN_MS;
  var lost = false;
  var url = document.body ? document.body.getAttribute("data-events") : null;

  Atlas.live = {
    state: function () {
      if (!source) { return url && window.EventSource ? "closed" : "off"; }
      return ["connecting", "open", "closed"][source.readyState] || "closed";
    }
  };
  if (!url || !window.EventSource) {
    return;
  }

  function fire(name) {
    timers[name] = null;
    document.body.dispatchEvent(new CustomEvent("atlas:" + name, { bubbles: true }));
  }

  function schedule(name) {
    if (!timers[name]) {
      timers[name] = setTimeout(function () { fire(name); }, DEBOUNCE_MS);
    }
  }

  function connect() {
    var es = new EventSource(url);
    source = es;
    es.addEventListener("open", function () {
      delay = RETRY_MIN_MS;
      if (lost) {
        lost = false;
        NAMES.forEach(schedule);
      }
    });
    NAMES.forEach(function (name) {
      es.addEventListener(name, function () { schedule(name); });
    });
    es.addEventListener("error", function () {
      lost = true;
      if (es.readyState === 2) { // CLOSED: the browser will not retry by itself
        setTimeout(connect, delay);
        delay = Math.min(delay * 2, RETRY_MAX_MS);
      }
    });
  }

  connect();
  window.addEventListener("pagehide", function () {
    if (source) { source.close(); }
  });
})();
