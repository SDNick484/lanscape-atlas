/* lanscape-atlas: small helpers shared by the Topology and Floor plan pages (plain ES2017,
 * no libraries, no build step). Loaded with `defer` before the page scripts; exposes
 * Atlas.isId and Atlas.placeSlot.
 */
(function () {
  "use strict";

  var Atlas = (window.Atlas = window.Atlas || {});
  var PLACE_COLOURS = 10; // --place-0 .. --place-9 in app.css

  // A database id as the server sends it: a positive whole number.
  Atlas.isId = function (v) {
    return typeof v === "number" && isFinite(v) && Math.floor(v) === v && v > 0;
  };

  // The palette slot (0 .. PLACE_COLOURS - 1, CSS var --place-N) of a place id, or -1 for
  // no place: the one rule for room colours, so a room has the same colour on every page.
  Atlas.placeSlot = function (placeId) {
    return Atlas.isId(placeId) ? placeId % PLACE_COLOURS : -1;
  };
  Atlas.PLACE_COLOURS = PLACE_COLOURS;
})();
