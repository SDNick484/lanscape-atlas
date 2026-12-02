# Floor plan

Part of the [lanscape-atlas README](../README.md). This page is the manual for the Floor plan
page; the settings it mentions are in the README's [Configuration](../README.md#configuration).

The **Floor plan** page (`/floorplan`) puts devices on a map of your home.

- **Start a plan.** With no plan yet, the page offers two choices:
  - *Upload an image*: a PNG, JPG or SVG up to 10 MiB. Replacing the image later
    requires the same aspect ratio, so room outlines and device points stay valid.
  - *Start a blank plan*: type the floor's width and depth in feet or metres (each 1 m
    to 300 m). The plan is drawn as a grid of 1 ft squares with a heavier line every
    10 ft (or 0.5 m squares, heavier every 5 m); zoomed out so far that a square is
    under 6 px on screen, only the heavier lines show. The page opens in *Draw room*
    mode, ready for the first room.
- **Add an image to a blank plan** with *Add an image*. The blank plan's real width
  carries over as the image's scale. With no rooms or walls drawn, an image of any
  aspect ratio is accepted (the plan's depth then follows the image). **Once rooms or
  walls exist, an image whose aspect ratio differs from the plan is refused: crop it
  to the plan's proportions first.** There is no way back from image to blank, other than undo.
- **Set scale** (image plans). Press *Set scale*, click the two ends of something whose
  length you know (a wall, a door), type that length and press *Save scale* or Enter.
  Lengths can be written `14'6"`, `14' 6"`, `14 ft`, `174 in`, `4.4 m` or `440 cm`; a
  bare number, zero, a negative length, `5'13"` or text is refused with a message and
  nothing is saved. Setting the scale again replaces it; rooms and devices keep their
  positions. Once a scale is set, the line you draw also shows its current length.
- **Units.** When the plan has a scale (a blank plan always does), the toolbar shows
  the plan's real size and an *ft* / *m* toggle. Imperial lengths show to the nearest
  inch (`14' 6"`), metric to the nearest centimetre (`4.42 m`). Units are for display
  only; sizes are stored in millimetres.
- **Draw rooms.** Press *Draw room*, click the corners, close the shape (click the
  first corner or *Close room*), name it ("Room A") and save. Saving an existing name
  redraws that room. Rename rooms from the Rooms list. A device point must lie
  inside its room; a point on an edge counts as inside.
- **Place devices.** Drag a device from the list onto a room, drag a placed device to
  move it within its room, or select it and use the arrow keys. To place a device
  without a pointer, Tab to it in the *Not on the plan* list and press Enter (or
  Space) to pick it up: a preview point appears in the device's room, or in the first
  room with an outline. The arrow keys move the point (hold Shift for bigger steps; it
  stays inside the room), Page Up and Page Down or the *Room* list in the "Placing"
  card choose another room, Enter (or *Drop here*) drops it and Escape (or *Cancel*)
  puts it back. The status line, which screen readers announce, says what happened,
  and focus moves to the placed device so the arrow keys can nudge it further. Picking
  up a device needs a room with an outline. Nothing is written
  until you press *Save changes*; *Discard* drops the pending edits. If another tab
  or Claude moved the same device in the meantime, the save is refused (409) and the
  page stays as it is with a message and two choices: *Keep editing* (your placements
  are kept, and saving again replaces the other change to those devices) or *Reload and
  discard*. Nothing is overwritten until you choose.
- **Roaming devices** (phones, laptops) belong to a room's list but have no point on
  the plan. Tick *roaming* next to the device in the list, or press *Mark roaming* (and *Mark fixed* to undo it) on its device page.
  Turning roaming off leaves the device in that room's list, ready to be dropped.
- **Draw walls and doors.** Press *Draw* and pick a tool. Drawing is a picture only:
  rooms stay the outlines made with *Draw room*, and placement and Bluetooth use those.
  - *Wall*: click the start, then the end. *Polyline*: each click adds a corner;
    double-click or Enter ends it, a click on the first corner closes it, Escape cancels.
    A second click on the same spot (a double-click) never makes a zero-length wall.
  - *Typed length* (plans with a scale): after the first point, type a length (`10'`,
    `3.5 m`, the same formats as *Set scale*) and press Enter; the next point goes
    exactly that far toward the pointer. A length that would run off the plan is refused.
  - *Shift* locks a wall to 0°, 45° or 90°, measured on the real plan, so 45° looks
    square on a plan that is not.
  - *Snap* (toolbar, on by default; hold Alt to stop it for a moment): a point within
    8 px of a wall corner or a room corner takes it exactly, otherwise it goes to the
    1 ft (or 0.5 m) grid on a blank plan or an image plan with a scale. *Draw room*
    corners snap to wall corners too, so rooms line up with the walls.
  - *Door*: point at a wall to see the door (80 cm or 32 in wide, 4% of the plan's
    width on an image without a scale), click to place it. It sits on the wall's line
    at the wall's angle and is drawn as a gap in the wall with its swing.
  - *Select*: click a wall or door, drag it to move it, drag a wall corner to reshape
    it or a door's end to change its width; *Flip door* cycles which side it swings to
    and which end the hinge is on; Delete (or *Delete*) removes it; the arrow keys
    nudge it.
  - With a scale, each wall segment shows its length (*Show lengths* in the toolbar)
    and a wall being drawn shows its length as you go.
  - *Undo* and *Redo* (Ctrl+Z, Ctrl+Shift+Z or Ctrl+Y; Cmd on a Mac) step through the
    pending edits: a finished drag, click, key press or typed name is one step, up to 100
    steps. They are off while you type in a field, and the history clears on *Save changes*,
    *Discard*, and after a refused save (409) is re-based onto the current drawing.
  - Nothing is written until *Save changes*; *Discard* drops the pending drawing, and
    leaving the page asks first. While a drawing edit is pending the page stays in
    Draw mode, and while a placement is pending *Draw* is disabled, so one save never
    mixes the two. If another tab (or an undo) changed the drawing since the page
    loaded, the save is refused (409) and nothing is written, but the page keeps your
    work: new shapes are re-based onto the current drawing, and you save again. Pending
    edits to a shape that changed or was removed meanwhile are listed, and dropped only
    if you choose *Drop those edits, keep the rest*; *Reload and discard* throws it all
    away and *Keep editing* leaves things as they are. A label's text is kept when you
    click away from its box (an empty box just closes). Shapes never take clicks outside Draw mode. Up to 5,000 shapes per plan.
  - Drawing is page-only: there is no API or MCP write for it. `GET /api/v1/floorplan`
    lists the shapes (`shapes`); `get_floor_plan` gives only a summary (see MCP below).
- **Draw furniture, fixtures and labels.** Also under *Draw*, and also a picture only.
  Furniture sits at the bottom of the drawing, under the walls, with a light fill; labels
  sit above the rooms and under the device markers.
  - *Furniture rectangle*: drag from one corner to the opposite corner. In *Select* a
    rectangle has four corner handles (the opposite corner stays put) and a round handle
    above its top edge that turns it (hold Shift for 15° steps). Rotation is measured on
    the real plan, so a square stays square on a plan that is not.
  - A rectangle never leaves the plan. Moving, resizing or turning it stops where a
    corner would cross the edge, and the server refuses (422) a rectangle whose rotated
    corner is outside the plan rather than clamping it.
  - *Furniture outline*: click the corners like a polyline (3 to 500); double-click or
    Enter finishes it, a click on the first corner closes it, Escape cancels. Drag a
    corner in *Select* to reshape it.
  - *Label*: click where the text goes, type it and press Enter (Escape cancels). Text
    stays the same size on screen at any zoom.
  - **Name or text** (the box in the Draw panel) names the selected furniture, which is
    optional, or edits the selected label's text, which cannot be empty. Text is trimmed
    and at most 80 characters, and is always shown as plain text.
  - With a scale, each rectangle shows its width × depth (*Show lengths*), and each
    room shows its approximate area under its name: `≈ 180 sq ft` (whole square feet) or
    `≈ 16.7 m²` (0.1 m²). It is the room outline's area, not what the walls enclose. A
    room outline that crosses itself shows no area.
- **Undo.** Every plan, room, placement and drawing change (including creating a blank
  plan, adding an image, the scale and the units) is a batch in History and can be
  undone like any other change. Undoing the plan's creation is refused while rooms or
  walls and doors drawn after it still exist: undo or delete those first.
- **Zoom and pan** work in every mode. Zoom from 1x (*Fit*, the whole plan) to 8x with
  the mouse wheel or a trackpad pinch (about the pointer), a two-finger pinch on a touch
  screen, the *+* / *−* buttons, or the `+`, `-` and `0` (fit) keys while the plan has
  focus. Pan by dragging empty plan space, or hold Space and drag anywhere on the plan;
  a press that moves less than 4 px is still a click, so *Draw room* corners work as
  before. Device markers and labels keep their size on screen. The view is not saved.
- **Search.** Type a device name, IP or MAC, or a room name, in the search box and pick
  a result (arrow keys and Enter work too). A placed device is zoomed to, centred,
  selected and pulsed; a roaming device, or one waiting in a room's list, shows its room
  and its list entry; an unassigned device shows its list entry; a room is zoomed to fit
  and highlighted. Devices are ranked as on Topology (`GET /floorplan/search?q=`).

HTTP: `GET /api/v1/floorplan` returns the plan, rooms and device placements (the plan
has no `file_name`, as in MCP),
`PUT /api/v1/floorplan/rooms` saves a room, `PUT /api/v1/floorplan/rooms/{id}/name` with
`{"name": ...}` renames one (404 unknown room, 422 a blank or taken name), and
`POST /api/v1/floorplan/placements` saves placements (with `based_on` batch ids for
stale-write detection). MCP: `save_room` and `rename_room` do the same, with actor `claude`.

MCP: `get_floor_plan` and `place_devices` are **text only**. They return room names,
polygons and device positions; image bytes and file paths are never served, so the
plan image reaches a browser only through the web UI. Writes use actor `claude`. The
plan carries `blank`, `width_mm` (its real width, or null for an image without a
scale) and `units`; a blank plan's `width` and `height` are millimetres, an image's
are pixels. Creating a blank plan, the scale and the units are set on the page only.
`drawing` summarizes what was drawn, with no geometry:
`{"counts": {"wall": 3, "door": 1, "furniture": 2, "label": 1}, "furniture": ["Couch"],
"labels": ["Patio"]}` (the names of named furniture, and every label's text). The drawing is
visual and page-only; rooms remain the polygons.

The image is stored in `$DATA_DIR/floorplan` (mode 0750, created by
`deploy/setup-alpine.sh`; create it yourself on a manual install) and is never in
git. A floor plan is personal data: keep room names and images out of the repository.
Put real room names in a denylist file and point `LANSCAPE_LEAK_DENYLIST` (or
`LANSCAPE_DENYLIST`) at it; `scripts/check_leaks.py` also rejects tracked image files.

**Upgrading from Phase 1.** The database migrates from schema v1 to v2 on start. The
scripted install backs up `atlas.db` first. On a manual install, copy `atlas.db`
before upgrading. The floor plan images live in `$DATA_DIR/floorplan`; back that
directory up together with `atlas.db` (`lanscape-atlas backup`, below, does both; the
installer's own pre-upgrade copy covers `atlas.db` only).
Schema v5 (blank plans and scale) rebuilds the `floor_plan` table on start; an existing
plan keeps its image, has no scale and shows imperial units until you change them. Schema v6 adds the
`plan_shape` table for drawn walls, doors, furniture and labels; nothing existing changes.
Schema v8 rebuilds the `observation` table on start so that duplicate detection uses a 16-byte
digest of each payload instead of an index holding a second copy of it. Existing observations
are kept. The rebuild takes a moment on a large table, and the file only shrinks after a
`VACUUM` (for example `sqlite3 atlas.db VACUUM` with the service stopped); until then, new
observations reuse the freed pages.
