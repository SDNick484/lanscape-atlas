/* lanscape-atlas floor plan page: the search box (spec §4.2). Plain ES2017, no
 * libraries, no build step. Loaded with `defer` after atlas-search.js, floorplan-view.js
 * and floorplan.js; it uses LanscapeFP.page (revealDevice / revealRoom / clearFound).
 *
 * The same combobox as Topology's (atlas-search.js): typing queries
 * GET /floorplan/search?q= after 200 ms; ArrowDown / ArrowUp move through the results,
 * Enter (or a click) picks one, Escape closes the list. Results are ranked devices then
 * rooms, each tagged `kind: "device" | "room"`; names are untrusted and only ever set as
 * textContent. Emptying the box clears the highlight a pick left behind.
 */
(function () {
  "use strict";

  var FP = window.LanscapeFP || {};
  var Atlas = window.Atlas;
  var app = document.getElementById("fp-app");
  var input = document.getElementById("fp-search");
  var list = document.getElementById("fp-search-list");
  if (!app || !input || !list || !FP.page || !Atlas) {
    return;
  }
  var ROOT = app.getAttribute("data-root") || "";

  Atlas.combobox({
    input: input,
    list: list,
    idPrefix: "fp-search-opt-",
    search: function (q) { return Atlas.http.json("GET", ROOT + "/floorplan/search?q=" + encodeURIComponent(q)); },
    option: function (r) {
      var kind = r.kind === "room" ? "room" : "device";
      var id = kind === "room" ? r.place_id : r.device_id;
      if (!Atlas.isId(id)) {
        return null;
      }
      var name = typeof r.name === "string" && r.name.trim() ? r.name : (kind === "room" ? "Room" : "Device") + " #" + id;
      return {
        name: name,
        tag: kind === "room" ? "room" : typeof r.type === "string" ? r.type : "",
        attrs: { "data-kind": kind, "data-id": id },
        value: { kind: kind, id: id, name: name },
      };
    },
    onPick: function (v) {
      input.value = v.name;
      if (v.kind === "room") {
        FP.page.revealRoom(v.id);
      } else {
        FP.page.revealDevice(v.id);
      }
    },
    onEmpty: function () { FP.page.clearFound(); },
  });
})();
