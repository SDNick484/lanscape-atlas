/* lanscape-atlas Inbox page (plain ES2017, no libraries, no build step). Loaded with
 * `defer` after atlas-common.js, atlas-http.js and atlas-search.js. Everything here is
 * an enhancement: without it the Inbox still works (the claim search is a GET form that
 * lists matches as buttons, and "Select all" is a link to ?select=all).
 *
 *  - Select all / Select none tick or clear every device checkbox without a reload, and
 *    "n selected" is kept up to date; Mark known / Mark unwanted are disabled while
 *    nothing is ticked.
 *  - Each claim search field becomes a combobox (atlas-search.js) over
 *    GET {root}/inbox/search?q=; picking a device submits that interface's claim form.
 *
 * The page is never re-rendered by a live event (it has no hx-trigger), so nothing here
 * has to keep ticked boxes across a refresh. Names are untrusted: only textContent.
 */
(function () {
  "use strict";

  var Atlas = window.Atlas;
  var script = document.currentScript;
  var ROOT = (script && script.getAttribute("data-root")) || "";
  var bulk = document.getElementById("inbox-bulk");
  if (!Atlas || !Atlas.combobox || !Atlas.http) {
    return;
  }

  function boxes() {
    return document.querySelectorAll('input[type="checkbox"][name="device_id"][form="inbox-bulk"]');
  }

  function refreshCount() {
    if (!bulk) { return; }
    var n = 0;
    boxes().forEach(function (b) { if (b.checked) { n += 1; } });
    var out = document.getElementById("inbox-selected");
    if (out) { out.textContent = n ? "(" + n + " selected)" : ""; }
    bulk.querySelectorAll('button[name="action"]').forEach(function (b) { b.disabled = n === 0; });
  }

  if (bulk) {
    document.querySelectorAll("a[data-select]").forEach(function (a) {
      a.addEventListener("click", function (ev) {
        ev.preventDefault();
        var on = a.getAttribute("data-select") === "all";
        boxes().forEach(function (b) { b.checked = on; });
        refreshCount();
      });
    });
    document.addEventListener("change", function (ev) {
      var t = ev.target;
      if (t && t.name === "device_id" && t.getAttribute && t.getAttribute("form") === "inbox-bulk") {
        refreshCount();
      }
    });
    // The browser may restore ticked boxes on Back; show the real count.
    window.addEventListener("pageshow", refreshCount);
    refreshCount();
  }

  document.querySelectorAll(".claim").forEach(function (row, n) {
    var input = row.querySelector('.claim-find input[name="q"]');
    var holder = row.querySelector(".claim-search");
    var pick = row.querySelector(".claim-pick");
    if (!input || !holder || !pick) { return; }
    var list = document.createElement("ul");
    list.id = "inbox-claim-list-" + n;
    list.className = "claim-list";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Search results");
    list.hidden = true;
    holder.appendChild(list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", list.id);

    Atlas.combobox({
      input: input,
      list: list,
      idPrefix: "inbox-claim-opt-" + n + "-",
      search: function (q) { return Atlas.http.json("GET", ROOT + "/inbox/search?q=" + encodeURIComponent(q)); },
      option: function (r) {
        if (!Atlas.isId(r.device_id)) { return null; }
        var name = typeof r.name === "string" && r.name.trim() ? r.name : "Device #" + r.device_id;
        return {
          name: name,
          tag: typeof r.type === "string" ? r.type : "",
          attrs: { "data-id": r.device_id },
          value: { id: r.device_id, name: name },
        };
      },
      onPick: function (v) {
        input.value = v.name;
        var old = pick.querySelector('input[type="hidden"][name="device_id"]');
        if (old) { old.remove(); }
        var hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "device_id";
        hidden.value = String(v.id);
        pick.appendChild(hidden);
        pick.requestSubmit();
      },
    });
  });
})();
