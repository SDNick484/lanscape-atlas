/* lanscape-atlas: the fetch-and-JSON helper shared by the Topology and Floor plan pages
 * (plain ES2017, no libraries, no build step). Loaded with `defer` before the page
 * scripts; exposes Atlas.http.
 *
 *   send(method, url, {csrf, body, keepalive})  resolves {r, data} for any HTTP status
 *       (data is null when the body is not JSON) and rejects only on a network error;
 *       for the callers that branch on the status (a 409, say)
 *   json(method, url, {csrf, body, keepalive})  resolves the parsed body and rejects
 *       with an Error carrying the server's `detail` (else "request failed (HTTP n)")
 *   text(url)                                   resolves the body as text, or null
 *   detail(res, fallback)                       res.data.detail when it is a string
 *
 * Everything is same-origin with cookies; a request that is not a GET sends the CSRF
 * token in X-CSRF-Token and the body as JSON. Everything it returns is untrusted.
 */
(function () {
  "use strict";

  var Atlas = (window.Atlas = window.Atlas || {});

  function send(method, url, o) {
    o = o || {};
    var opts = { method: method, credentials: "same-origin", headers: { Accept: "application/json" } };
    if (o.keepalive) {
      // Lets a final save outlive the page on unload.
      opts.keepalive = true;
    }
    if (method !== "GET") {
      opts.headers["Content-Type"] = "application/json";
      opts.headers["X-CSRF-Token"] = o.csrf || "";
      opts.body = JSON.stringify(o.body === undefined ? {} : o.body);
    }
    return fetch(url, opts).then(function (r) {
      return r.json().then(
        function (data) { return { r: r, data: data }; },
        function () { return { r: r, data: null }; }
      );
    });
  }

  function detail(res, fallback) {
    var d = res.data && res.data.detail;
    return typeof d === "string" ? d : fallback;
  }

  function json(method, url, o) {
    return send(method, url, o).then(function (res) {
      if (!res.r.ok) {
        throw new Error(detail(res, "request failed (HTTP " + res.r.status + ")"));
      }
      return res.data;
    });
  }

  function text(url) {
    return fetch(url, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (r) { return r.ok ? r.text() : null; });
  }

  Atlas.http = { send: send, json: json, text: text, detail: detail };
})();
