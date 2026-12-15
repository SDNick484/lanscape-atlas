"""MCP server (spec section 8.3): look up, rename and place devices from Claude.

``build_mcp`` registers exactly the tools in ``TOOL_NAMES`` on an SDK
``MCPServer`` (the mcp 2.x name for FastMCP). ``create_app`` mounts it at ``/mcp``
with the streamable HTTP transport; auth is the app's bearer-token middleware.

- Reads take ``service.lock`` (one shared sqlite connection, Ruling 30).
- Writes go through ``Service`` with ``actor="claude"``, so they show in history
  as Claude's changes and can be undone.
- Expected failures come back as tool errors (``isError``) with a plain message:
  ``"device 42 not found"``, ``"undo conflict with batches [17, 19]"``,
  ``"scan refused: scan_policy=never"`` or an ``Invalid``'s own text. Anything
  else is left to the SDK, which reports only ``Error executing tool <name>``.
- Outputs are built from ``service.queries`` dataclasses only; settings (router
  password, API token) are never read here.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ValidationError

from lanscape_atlas import __version__
from lanscape_atlas.collectors.nmap import ScanRefused
from lanscape_atlas.errors import Invalid, NotFound, classify, message_of, unexpected
from lanscape_atlas.service import Service, StaleShapes, StaleWrite, UndoConflict, queries
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.web.ble_api import (
    age_seconds,
    candidates_payload,
    find_row_dict,
    hidden_dict,
    hide_candidate,
    require_candidate,
    scanner_dict,
)
from lanscape_atlas.web.floorplan_api import PlacementsBody, apply_placements
from lanscape_atlas.web.topology import (
    LinkBody,
    PlaceholderBody,
    create_placeholder,
    topology_graph,
)
from lanscape_atlas.web.topology import add_link as draw_link
from lanscape_atlas.web.zwave_api import mesh_payload

ACTOR = "claude"
MAX_LIMIT = 200

TOOL_NAMES = (
    "find_device",
    "list_devices",
    "get_device",
    "list_services",
    "update_device",
    "claim_interface",
    "set_place",
    "forget_device",
    "run_deep_scan",
    "recent_changes",
    "undo",
    "get_floor_plan",
    "place_devices",
    "where_is",
    "ble_candidates",
    "claim_ble",
    "hide_ble",
    "unclaim_ble",
    "unhide_ble",
    "link_scanner",
    "get_ble_identities",
    "list_ble_hidden",
    "list_ble_scanners",
    "get_topology",
    "add_link",
    "remove_link",
    "add_placeholder",
    "save_room",
    "rename_room",
    "get_collector_status",
    "get_zwave_mesh",
)

INSTRUCTIONS = (
    "lanscape-atlas is an inventory of the devices on a home network. Use find_device or "
    "list_devices to locate a device, get_device for its full record, and update_device / "
    "set_place / claim_interface to name, place or merge devices. Every change you make is "
    "recorded as actor 'claude' and can be reverted with undo(batch_id). get_floor_plan lists "
    "rooms and where devices sit (plus a summary of what was drawn: counts, furniture names "
    "and labels; the drawing itself is page-only and visual, and rooms remain the polygons); "
    "place_devices puts devices in rooms or at points on the plan. "
    "where_is finds where a Bluetooth tag or device was last heard; ble_candidates lists unclaimed "
    "Bluetooth devices, claim_ble attaches one to a device and hide_ble hides a neighbour's "
    "device that keeps showing up. Devices that rotate their Bluetooth address (most phones "
    "and watches) are not findable. unclaim_ble detaches a claimed identity (ids from "
    "get_ble_identities), unhide_ble lists a hidden one again (ids from list_ble_hidden), and "
    "link_scanner links a Bluetooth proxy (ids from list_ble_scanners) to the device it runs on. "
    "get_topology returns the network graph; add_link and remove_link edit the links you drew, "
    "and add_placeholder adds a device for hardware that cannot be scanned, such as an "
    "unmanaged switch. save_room draws or redraws a room polygon and rename_room renames one "
    "(devices keep their room). get_collector_status says whether each collector is healthy. "
    "get_zwave_mesh shows the Z-Wave mesh: Z-Wave is read from Hubitat, and Atlas cannot change "
    "the mesh. "
    "Every write returns a batch_id for undo."
)

Scanner = Callable[[int], Awaitable[None]]
BluetoothGetter = Callable[[], Any]

_NO_ENTITY = re.compile(r"^no (\w+) with id (-?\d+)$")


def error_message(exc: BaseException) -> str | None:
    """The plain tool-error text for an expected failure, or ``None`` if unexpected."""
    if isinstance(exc, UndoConflict):
        if not exc.conflicting and exc.reason:
            return f"undo conflict: {exc.reason}"
        return f"undo conflict with batches {list(exc.conflicting)}"
    if isinstance(exc, StaleShapes):  # page-only today; checked before its base class
        return f"{exc}; reload the floor plan and redo the drawing edits"
    if isinstance(exc, StaleWrite):
        return (
            f"placement changed since it was read for devices {list(exc.conflicting)}; "
            "call get_floor_plan and retry with the new last_batch values"
        )
    if isinstance(exc, ScanRefused):
        return f"scan refused: {message_of(exc, 'refused')}"
    # NotFound, Invalid and OverflowError (an id beyond sqlite's INTEGER range): the shared
    # mapping in lanscape_atlas.errors. A bare KeyError or ValueError is a bug, not listed.
    known = classify(exc)
    if known is None:
        return None
    if known.status == 404:
        m = _NO_ENTITY.match(known.message)
        return f"{m[1]} {m[2]} not found" if m else known.message
    return known.message


def _tool_error(msg: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=msg)], is_error=True)


def _log_unexpected(exc: Exception, fn: Callable[..., Any]) -> None:
    # A bare KeyError or ValueError lands here too: it is a bug, so log it with its
    # traceback. The SDK then answers with its generic "Error executing tool" text.
    unexpected(exc, f"MCP tool {fn.__name__}")


def _plain_errors[F: Callable[..., Any]](fn: F) -> F:
    """Turn expected exceptions into an ``isError`` result carrying only the message.

    Raising the SDK's ``ToolError`` would prefix ``Error executing tool <name>:``;
    returning the result directly keeps the message exactly as documented. The
    wrapper keeps ``fn``'s signature (``functools.wraps``), which the SDK reads to
    build the input schema.
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                msg = error_message(exc)
                if msg is None:
                    _log_unexpected(exc, fn)
                    raise
                return _tool_error(msg)

        return run_async  # type: ignore[return-value]

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            msg = error_message(exc)
            if msg is None:
                _log_unexpected(exc, fn)
                raise
            return _tool_error(msg)

    return run  # type: ignore[return-value]


def _validated[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    """``model`` built from ``data`` under the API's limits; ``Invalid`` if refused."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise Invalid(f"invalid {where}: {first['msg']}") from None


def _cap(limit: int) -> int:
    return max(1, min(limit, MAX_LIMIT))


def build_mcp(
    service: Service,
    scanner: Scanner,
    bluetooth: BluetoothGetter | None = None,
    *,
    candidate_min_rssi: int = -80,
    hub_host: str | None = None,
) -> MCPServer[Any]:
    """An ``MCPServer`` exposing the inventory through exactly the tools in ``TOOL_NAMES``.

    ``scanner(device_id)`` starts a background deep scan or raises ``KeyError`` /
    ``ScanRefused``; ``create_app`` passes one built on ``web.deep_scan.start_deep_scan``.
    ``bluetooth()`` returns the ``BluetoothRuntime`` or ``None`` (no Home Assistant).
    ``candidate_min_rssi`` is ``[bluetooth] candidate_min_rssi``: weaker candidates are
    listed by ``ble_candidates`` only with ``include_weak``.
    ``hub_host`` is the host of ``[hubitat] url``, used to link the hub to its device.
    """
    # MCPServer() calls logging.basicConfig(level=INFO) on the root logger; logging
    # setup belongs to the application, so undo that side effect.
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        mcp: MCPServer[Any] = MCPServer(
            "lanscape-atlas",
            title="lanscape-atlas",
            instructions=INSTRUCTIONS,
            version=__version__,
        )
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    def tool[F: Callable[..., Any]](
        title: str | None = None, annotations: ToolAnnotations | None = None
    ) -> Callable[[F], F]:
        def register(fn: F) -> F:
            mcp.add_tool(_plain_errors(fn), title=title, annotations=annotations)
            return fn

        return register

    # ------------------------------------------------------------------ reads

    @tool()
    def find_device(query: str) -> list[dict[str, Any]]:
        """Find devices matching an IPv4 address (current lease), a MAC address (full or
        partial, e.g. "00:00:5e:00:53" or "5e0053"), or text in the device name, vendor
        or a hostname. Returns device summaries (id, name, type, ipv4, macs, vendor,
        place, online, trust, ...); an empty list if nothing matches."""
        with service.lock:
            found = queries.find_devices(
                service.conn, query, window_min=service.ip_match_window_min
            )
            return [asdict(d) for d in found]

    @tool()
    def list_devices(
        online: bool | None = None,
        type: str | None = None,
        trust: str | None = None,
        place: str | None = None,
        ap_node: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List device summaries ordered by id. Optional exact-match filters: online
        (true/false), type (e.g. "phone", "nas"), trust ("new", "known", ...), place
        name, ap_node (the Wi-Fi node's MAC); q is a case-insensitive substring of the
        name, vendor or hostname, an exact current IPv4, or a full or partial MAC.
        Returns {items, total, limit, offset, next_offset}: total counts every match, and
        a next_offset that is not null means the list was cut; call again with offset set
        to it. Paginate with limit (default 50, max 200) and offset."""
        with service.lock:
            return queries.device_page(
                service.conn,
                online=online,
                type=type,
                trust=trust,
                place=place,
                ap_node=ap_node,
                q=q,
                limit=_cap(limit),
                offset=max(0, offset),
                window_min=service.ip_match_window_min,
            )

    @tool()
    def get_device(device_id: int) -> dict[str, Any]:
        """Full record of one device: summary fields plus owner, notes, scan_policy,
        interfaces (MACs, Wi-Fi node, band, hostname hints), IP lease history, open
        services, and field_sources ({field: [actor, set_at]}, who last set each field)."""
        with service.lock:
            return asdict(
                queries.get_device(service.conn, device_id, window_min=service.ip_match_window_min)
            )

    @tool()
    def list_services(
        device_id: int | None = None, port: int | None = None
    ) -> list[dict[str, Any]]:
        """List network services (open ports found by scans or announced via mDNS/SSDP).
        Filter by device_id ("what's on the NAS?") and/or port ("what runs SSH?" -> 22);
        with neither, lists every service."""
        with service.lock:
            return [asdict(s) for s in queries.list_services(service.conn, device_id, port)]

    @tool()
    def recent_changes(
        limit: int = 20, actor: str | None = None, before: int | None = None
    ) -> dict[str, Any]:
        """The audit trail, newest first: one row per changed field with batch_id, actor
        ("user", "claude", "system" or "collector:<name>"), time, entity, field, and old
        and new values. Filter by actor; limit defaults to 20, max 200. Returns
        {items, total, limit, next_before}: total counts every row, and a next_before that
        is not null means older rows exist; call again with before set to it. Pass a row's
        batch_id to undo to revert that whole batch."""
        with service.lock:
            return queries.change_page(service.conn, limit=_cap(limit), actor=actor, before=before)

    # ----------------------------------------------------------------- writes

    @tool()
    def update_device(device_id: int, fields: dict[str, Any]) -> dict[str, int]:
        """Set user-facing fields on a device. Allowed keys: name, type, icon, owner,
        notes, trust, scan_policy, notify_presence (true/false: send online/offline
        notifications for it), and place_id (prefer set_place). Use null to clear a text
        field. Recorded as actor "claude"; returns {"batch_id": n} for undo."""
        return {"batch_id": service.update_device(ACTOR, device_id, fields)}

    @tool()
    def claim_interface(interface_id: int, device_id: int) -> dict[str, int]:
        """Attach an interface (typically a random/private Wi-Fi MAC that showed up as its
        own device) to device_id. The interface's old device is merged into device_id and
        removed if it has nothing left. Returns {"batch_id": n}; undo reverses it."""
        return {"batch_id": service.claim_interface(ACTOR, interface_id, device_id)}

    @tool()
    def set_place(device_id: int, place_name: str) -> dict[str, int]:
        """Put a device in a place (room or area such as "Office" or "Living room"),
        creating the place if it does not exist yet. Returns {"batch_id": n}."""
        return {"batch_id": service.set_place(ACTOR, device_id, place_name)}

    @tool()
    def forget_device(device_id: int) -> dict[str, int]:
        """Delete a device together with its interfaces, IP history and services (for example
        a stale random-MAC device). Refused while the device has links, Bluetooth identities or
        a linked Bluetooth scanner: remove those first. If it is seen on the network again it
        comes back as a new device. Returns {"batch_id": n}; undo(batch_id) restores it unless
        one of its interfaces has been seen again since."""
        return {"batch_id": service.forget_device(ACTOR, device_id)}

    @tool()
    async def run_deep_scan(device_id: int) -> dict[str, str]:
        """Start an on-demand nmap deep scan of a device's current IPv4 in the background.
        Refused when the device's scan_policy is "never", it has no current IPv4, or a
        scan of it is already running. Returns {"status": "started"}; results appear
        later in get_device / list_services."""
        await scanner(device_id)
        return {"status": "started"}

    @tool()
    def undo(batch_id: int) -> dict[str, int]:
        """Revert every change in a batch (batch ids come from recent_changes or a write
        tool's result). Fails with "undo conflict with batches [...]" if later changes
        touched the same fields; undo those first. Returns the new undo batch's id."""
        return {"batch_id": service.undo(ACTOR, batch_id)}

    # ------------------------------------------------------------ floor plan

    @tool(
        title="Get floor plan",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def get_floor_plan() -> dict[str, Any]:
        """The floor plan: plan (null when there is none; else width, height, updated_at,
        blank, width_mm and units: a blank plan has no image and its width and height are
        millimetres, an image plan's are pixels; width_mm is the plan's real-world width,
        null for an image without a scale; units is "imperial" or "metric", for display
        only; no image or file name), rooms (id, name, polygon: a list of
        [x, y] points), placed (fixed devices with a point), roaming (devices assigned to
        a room only, no point) and unplaced (no room, or a room but no point; each has
        place_id, null if none), and drawing: what was drawn on the plan by hand, as counts
        (per kind: wall, door, furniture, label), the names of named furniture and the
        texts of labels, never any geometry. The drawing is page-only and visual; rooms
        remain the polygons. Coordinates are normalized 0..1 across the plan image
        (x left to right, y top to bottom). Every device carries last_batch: pass it back
        in place_devices' based_on."""
        with service.lock:
            view = queries.floor_plan_view(service.conn, now=service.clock())
        # Drawn shapes are page-only pictures: a summary (counts and names), no geometry
        # (spec §6.6).
        view["drawing"] = queries.drawing_summary(view.pop("shapes"))
        view.pop("shapes_batch", None)
        plan = view["plan"]
        if plan is not None:
            view["plan"] = {
                k: plan[k] for k in ("width", "height", "updated_at", "blank", "width_mm", "units")
            }
        return view

    @tool(
        title="Place devices on the floor plan",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def place_devices(
        placements: list[dict[str, Any]], based_on: dict[str, Any] | None = None
    ) -> dict[str, int]:
        """Place devices on the floor plan in one batch. Each placement is {device_id,
        place_id, x, y, roaming}: place_id is a room id from get_floor_plan (null to
        unplace); x and y are normalized 0..1 coordinates and must fall inside that
        room's polygon; roaming=true puts the device in the room only (x and y null);
        roaming=false with a place_id and no x/y assigns the room without a point.
        Ids must be integers and roaming a boolean. based_on maps "<device_id>" to that
        device's last_batch from get_floor_plan (0 if it has never been placed). It may be omitted,
        but a missing entry counts as 0, so any device that was ever placed is then stale. If a
        device changed since, nothing is written and the error names the stale ids:
        call get_floor_plan and retry. Recorded as actor "claude"; returns {"batch_id":
        n} (0 if nothing changed); undo(batch_id) reverts it."""
        try:
            body = PlacementsBody.model_validate(
                {"placements": placements, "based_on": based_on or {}}
            )
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise Invalid(f"invalid placements: {where}: {first['msg']}") from None
        # Service.place_devices takes service.lock itself.
        return {"batch_id": apply_placements(service, ACTOR, body)}

    # ------------------------------------------------------------- bluetooth

    @tool(
        title="Where is a device",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def where_is(query: str) -> list[dict[str, Any]]:
        """Where a Bluetooth-tracked device was last heard. query is a case-insensitive
        substring of the device name ("" lists every claimed device). Each row: device_id,
        name, type, badge ("steady", "intermittent" or "not_heard_24h"), age_s (seconds
        since last heard, null if never) and last (null, or at, rssi, place_name, scanner_name,
        scanner_source). Only devices with a claimed Bluetooth identity are listed; devices
        that rotate their address are not findable."""
        with service.lock:
            now = service.clock()
            rows = bq.find(service.conn, query or None, now=now)
        return [{**find_row_dict(r), "age_s": age_seconds(r, now)} for r in rows]

    @tool(
        title="List unclaimed Bluetooth devices",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def ble_candidates(include_weak: bool = False) -> dict[str, Any]:
        """Unclaimed Bluetooth devices heard recently, strongest signal first: connected
        (Home Assistant link up, null when Home Assistant is not configured), min_rssi,
        weak_hidden (how many weaker than min_rssi were left out; pass include_weak=true to
        list them, as far-away ones are usually a neighbour's) and candidates, each with
        identity (pass to claim_ble), name, best_rssi, source, first_heard, last_heard,
        adverts and typical_gap_s. Holding a tag next to a scanner makes its best_rssi
        stand out."""
        runtime = bluetooth() if bluetooth else None
        return candidates_payload(runtime, min_rssi=candidate_min_rssi, include_weak=include_weak)

    @tool(
        title="Claim a Bluetooth device",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    async def claim_ble(
        candidate: str,
        device_id: int | None = None,
        new_name: str | None = None,
        new_type: str = "other",
    ) -> dict[str, int]:
        """Attach a candidate from ble_candidates to a device so where_is can find it.
        Give either device_id (an existing device) or new_name (creates a device of type
        new_type, default "other"). candidate is the identity string from ble_candidates.
        Recorded as actor "claude"; returns {"device_id", "batch_id"}; undo(batch_id)
        reverts it."""
        runtime = bluetooth() if bluetooth else None
        identity = require_candidate(runtime, candidate)
        did, batch_id = await asyncio.to_thread(
            lambda: service.claim_ble(
                ACTOR,
                identity,
                device_id=device_id,
                new_name=new_name,
                new_type=new_type if new_name is not None else None,
            )
        )
        return {"device_id": did, "batch_id": batch_id}

    @tool(
        title="Hide a Bluetooth device (not mine)",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    async def hide_ble(candidate: str) -> dict[str, Any]:
        """Hide a candidate from ble_candidates that is not the household's (typically a
        neighbour's device that keeps showing up), so it is no longer listed. candidate is
        the identity string from ble_candidates. Only a salted digest and a label (advert
        name or vendor) are kept. Claiming it later with claim_ble unhides it. Recorded as
        actor "claude"; returns {"id", "label", "batch_id"}; undo(batch_id) reverts it."""
        runtime = bluetooth() if bluetooth else None
        return await hide_candidate(service, runtime, ACTOR, candidate)

    # ---------------------------------------------- bluetooth: ids and unlinking

    @tool(
        title="List a device's Bluetooth identities",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def get_ble_identities(device_id: int) -> list[dict[str, Any]]:
        """The Bluetooth identities claimed by a device, oldest first: id (pass to
        unclaim_ble), kind, value (the address or beacon key) and created_at. Empty if
        none. A device that does not exist is an error."""
        with service.lock:
            if (
                service.conn.execute("SELECT 1 FROM device WHERE id = ?", (device_id,)).fetchone()
                is None
            ):
                raise NotFound(f"no device with id {device_id}")
            return bq.identities(service.conn, device_id)

    @tool(
        title="List hidden Bluetooth devices",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def list_ble_hidden() -> list[dict[str, Any]]:
        """Bluetooth devices hidden as "not mine", newest first: id (pass to unhide_ble),
        label and hidden_at. Only a label is kept for a hidden device, never its address."""
        with service.lock:
            return [hidden_dict(h) for h in bq.hidden(service.conn)]

    @tool(
        title="List Bluetooth scanners",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def list_ble_scanners() -> list[dict[str, Any]]:
        """Bluetooth proxies Home Assistant has reported: id (pass to link_scanner), source,
        name, device_id and device_name (the device it is linked to, null if none),
        place_name (that device's room), last_seen and suggestions (device ids that look
        like the device the scanner runs on). A scanner with no linked device records
        sightings without a room."""
        with service.lock:
            return [scanner_dict(s) for s in bq.scanners(service.conn)]

    @tool(
        title="Unclaim a Bluetooth identity",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
    )
    def unclaim_ble(identity_id: int) -> dict[str, int]:
        """Detach a claimed Bluetooth identity (id from get_ble_identities) from its device.
        The device and its past sightings stay; where_is no longer finds it by that
        identity. Recorded as actor "claude"; returns {"batch_id": n}; undo(batch_id)
        reattaches it."""
        return {"batch_id": service.unclaim_ble(ACTOR, identity_id)}

    @tool(
        title="Unhide a Bluetooth device",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def unhide_ble(hidden_id: int) -> dict[str, int]:
        """List a hidden device (id from list_ble_hidden) in ble_candidates again if it is
        still being heard. Recorded as actor "claude"; returns {"batch_id": n};
        undo(batch_id) hides it again."""
        return {"batch_id": service.unhide_ble(ACTOR, hidden_id)}

    @tool(
        title="Link a Bluetooth scanner to a device",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def link_scanner(scanner_id: int, device_id: int | None) -> dict[str, int]:
        """Link a Bluetooth scanner (id from list_ble_scanners) to the device it runs on, so
        sightings it hears get that device's room; device_id null unlinks it. Recorded as
        actor "claude"; returns {"batch_id": n} (0 if nothing changed); undo(batch_id)
        reverts it."""
        return {"batch_id": service.link_scanner(ACTOR, scanner_id, device_id)}

    # -------------------------------------------------------------- topology

    @tool(
        title="Get the topology",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def get_topology() -> dict[str, Any]:
        """The network graph: nodes (every device: id, name, type, icon, online, placeholder,
        place_id, and x, y: the saved position on the Topology page, null if never moved),
        edges (id, source and target device ids, kind "wired" or "wifi", manual: true for
        links drawn by hand, whose integer id remove_link takes; discovered links have ids
        like "ap-12" and cannot be removed) and places ({id, name} for every room). Wi-Fi
        edges are derived from the router's client list, one per pair of devices."""
        with service.lock:
            return topology_graph(service.conn)

    @tool(
        title="Add a link",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def add_link(
        a_device_id: int, b_device_id: int, kind: str, detail: str | None = None
    ) -> dict[str, int]:
        """Draw a link between two different devices. kind is "wired", "wifi" or
        "mesh_backhaul" (anything else is refused); detail is optional free text such as a
        port (at most 200 characters). Recorded as actor "claude"; returns
        {"batch_id", "link_id"}; undo(batch_id) removes it."""
        body = _validated(
            LinkBody,
            {
                "a_device_id": a_device_id,
                "b_device_id": b_device_id,
                "kind": kind,
                "detail": detail,
            },
        )
        return draw_link(service, ACTOR, body)

    @tool(
        title="Remove a link",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=False
        ),
    )
    def remove_link(link_id: int) -> dict[str, int]:
        """Delete a link by its integer id (an edge in get_topology with manual true).
        Recorded as actor "claude"; returns {"batch_id": n}; undo(batch_id) restores it."""
        return {"batch_id": service.remove_link(ACTOR, link_id)}

    @tool(
        title="Add a placeholder device",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def add_placeholder(name: str, type: str) -> dict[str, int]:
        """Add a device that cannot be scanned (an unmanaged switch or hub, say): a known
        device with no network interfaces, type such as "switch". Connect it with add_link.
        Recorded as actor "claude"; returns {"device_id", "batch_id"}; undo(batch_id)
        removes it."""
        return create_placeholder(
            service, ACTOR, _validated(PlaceholderBody, {"name": name, "type": type})
        )

    # ----------------------------------------------------------------- rooms

    @tool(
        title="Save a room",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def save_room(name: str, polygon: list[Any]) -> dict[str, int]:
        """Create the named room, or redraw it if it exists, from a polygon: a list of 3 to
        1000 [x, y] points, normalized 0..1 across the plan (x left to right, y top to
        bottom), not self-intersecting. Redrawing clears the point of any device in the room
        that now falls outside it. Recorded as actor "claude"; returns {"batch_id": n} (0 if
        nothing changed); undo(batch_id) restores the old room and those points."""
        return {"batch_id": service.save_room(ACTOR, name, polygon)}

    @tool(
        title="Rename a room",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, open_world_hint=False
        ),
    )
    def rename_room(place_id: int, new_name: str) -> dict[str, int]:
        """Rename a room (place_id from get_floor_plan or get_topology); its devices stay in
        it. A name already used by another room is refused. Recorded as actor "claude";
        returns {"batch_id": n} (0 if the name is unchanged); undo(batch_id) restores the
        old name."""
        return {"batch_id": service.rename_room(ACTOR, place_id, new_name)}

    # ------------------------------------------------------------ collectors

    @tool(
        title="Get collector status",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def get_collector_status() -> list[dict[str, Any]]:
        """Health of each collector, by name (the ones that have run): last_ok,
        last_error (already redacted of credentials), last_error_at, consecutive_failures
        and next_run_at. Empty before any collector has run."""
        with service.lock:
            return queries.collector_status(service.conn)

    @tool(
        title="Get the Z-Wave mesh",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def get_zwave_mesh() -> dict[str, Any]:
        """The Z-Wave mesh, read from Hubitat: nodes (key, node_id, device_id, name, state
        "hub", "ok", "failed" or "ghost", raw_state as Hubitat reports it, rssi_db, per,
        place_id, relays: how many routes pass through the node), hops (a, b, count of routes
        using the link, weak) with a nearer the hub, hub_device_id (the device the hub address
        belongs to, or null), ghosts (nodes Hubitat lists with no device: node_id, first_seen)
        and left (devices that dropped out of the mesh: device_id, name). Atlas cannot change
        the mesh; fix problems in Hubitat. Without Z-Wave data it is only the hub node."""
        with service.lock:
            return mesh_payload(
                service.conn, hub_host=hub_host, window_min=service.ip_match_window_min
            )

    return mcp
