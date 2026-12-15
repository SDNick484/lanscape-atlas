#!/usr/bin/env python3
"""Rewrite a real network capture into documentation-range values.

Usage:
    python scripts/anonymize.py --seed S [--names FILE] [--ble] in_file > out_file
    python scripts/anonymize.py --seed S [--names FILE] --hubitat DETAILS ROOMS --out-dir DIR

Reads ``in_file`` and writes the rewritten text to stdout. Exits 1 with a message on
stderr if the capture has more distinct addresses than the documentation ranges hold.

What is rewritten
-----------------
* MACs (colon, dash and Cisco dotted forms; upper or lower case, style preserved) map to
  ``00:00:5e:00:53:xx``; MACs with the locally-administered bit set map to
  ``02:00:5e:00:53:xx``. 256 distinct MACs per prefix; more raises ``ValueError``.
  ``--seed`` salts a stable hash that picks the slot, so different seeds give different
  mappings.
* IPv4 addresses map into ``192.0.2.0/24``, then ``198.51.100.0/24``, then
  ``203.0.113.0/24`` (762 usable addresses; .0 and .255 are skipped). The last octet is kept
  when that slot is free in the current net, otherwise the next free slot is used. Loopback,
  ``0.0.0.0``, ``255.255.255.255`` and addresses already in a documentation range are left
  unchanged. Everything else, public addresses included, is rewritten.
* Hostnames cannot be detected reliably in free-form text, so they are NOT rewritten
  automatically. Pass ``--names FILE`` (real hostnames, one per line) to rewrite exactly
  those strings, case-insensitively and on word edges, to ``host-<n>`` (n counts from 1 in
  order of first sight in the names file).

Bluetooth advert captures (``--ble``)
-------------------------------------
``--ble`` reads a Home Assistant advert capture: ONE JSON LIST of advert dicts, the objects
``bluetooth/subscribe_advertisements`` delivers (``address``, ``source``, ``rssi``, ``name``,
``manufacturer_data`` as ``{"<company id>": "<hex>"}``, optionally ``service_uuids``, ``time``).
JSON lines are not accepted. The output is the same list, pretty-printed. Rewritten:

* ``address`` and ``source`` (the scanner) map to ``00:00:5e:00:53:xx`` (one shared pool of
  256, one mapping per capture), static-random addresses included. The random bit is NOT
  kept: the output carries no real address or address type.
* Every iBeacon UUID (the 16 bytes inside the Apple, company ``76``, ``0215...`` frame of
  ``manufacturer_data``) and every other full UUID in a string value, except those on the
  Bluetooth base (``-0000-1000-8000-00805f9b34fb``), maps to
  ``00000000-0000-4000-8000-0000000000xx`` (256 slots; more raises ``ValueError``). The
  iBeacon major, minor and TX power are kept.
* ``raw`` (HA's advert bytes as hex) is parsed as Bluetooth AD structures: the UUID of an
  Apple iBeacon structure (``ff 4c 00 02 15``) is rewritten with the same mapping as
  ``manufacturer_data``, and local-name structures (types 0x08/0x09) go through ``--names``
  and the MAC/UUID rewriting below. A ``raw`` that does not parse is blanked (``""``).
* Every other string value, and every dict key (``service_data`` UUIDs), goes through
  ``--names``, then every MAC in it maps like ``address`` (style kept), then every dashed UUID
  maps as above. A string that is exactly a dashless 32-hex-digit UUID token maps to the
  dashless documentation UUID (case kept), except ``service_data`` and ``manufacturer_data``
  values, which are payloads.
* Advert local names often contain personal names ("Alex's phone"): pass ``--names``.
  Other manufacturer payloads and ``service_data`` values are copied as they are, apart from
  MACs in them: review them by hand.

Hubitat captures (``--hubitat``)
--------------------------------
``--hubitat DETAILS_FILE ROOMS_FILE --out-dir DIR`` reads the two payloads the Hubitat
collector fetches (``GET /hub/zwaveDetails/json`` and ``GET /hub2/roomsList``, each one JSON
object) and writes ``hubitat_zwave_details.json`` and ``hubitat_rooms.json`` into ``DIR``
(created if missing), pretty-printed. Rewritten:

* Device names (``deviceName``, ``zwDevices[*].name``/``label``/``displayName``, and the
  ``DEV-<id>`` entries of the room tree) become ``Light N``, one name per Hubitat device in
  both payloads, whichever field carried it.
* Hubitat device ids are renumbered from 101 in order of first sight, in every place that
  carries one (``deviceId``, ``zwDevices[*].id``, ``DEV-<id>`` keys, ``children[].data.id``),
  so the two payloads still agree. Details are read before rooms.
* Room names become ``Room A``, ``Room B``, ... (``Room AA`` after ``Room Z``). Room ids are
  kept: they are not device ids.
* Every other string goes through ``--names`` and the MAC and IPv4 rewriting above.
* Kept as they are: node ids, ``deviceNetworkId``, routes, signal values (``lwrRssi``,
  ``per``, ``neighbors``), state, timestamps, and driver types (``data.type``). Review those,
  and any key the hub added that this script does not know, by hand before you commit the
  output.

The mapping is deterministic per ``Anonymizer`` instance and never written to disk, so keep
the real input out of the repository. Run ``scripts/check_leaks.py`` on the output.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import ipaddress
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

_MAC_RE = re.compile(
    r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2})"
    r"(?![0-9A-Fa-f])"
    r"|(?<![0-9A-Fa-f.])(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}(?![0-9A-Fa-f])"
)
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.]*\d)")

_UUID_RE = re.compile(
    r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    r"(?![0-9A-Fa-f])"
)
_HEX32_RE = re.compile(r"[0-9A-Fa-f]{32}")
_BT_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"
_IBEACON_AD_PREFIX = bytes.fromhex("4c000215")  # Apple company id (LE), iBeacon type, length
_AD_MANUFACTURER = 0xFF
_AD_NAMES = (0x08, 0x09)  # shortened / complete local name
_APPLE_KEY = "76"
_IBEACON_HEX_PREFIX = "0215"
_BLE_UUID_FMT = "00000000-0000-4000-8000-0000000000{:02x}"
_DOC_NETS = ("192.0.2", "198.51.100", "203.0.113")
_UNCHANGED = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/32"),
    ipaddress.ip_network("255.255.255.255/32"),
    *(ipaddress.ip_network(f"{n}.0/24") for n in _DOC_NETS),
)
_SLOTS = range(1, 255)


def _plain_mac(raw: str) -> str:
    digits = re.sub(r"[^0-9a-fA-F]", "", raw).lower()
    if len(digits) != 12:
        raise ValueError(f"invalid MAC address: {raw!r}")
    return digits


class Anonymizer:
    def __init__(self, seed: str, names: list[str] | None = None) -> None:
        self.seed = seed
        self._macs: dict[str, str] = {}
        self._mac_used: dict[bool, set[int]] = {False: set(), True: set()}
        self._ble_addrs: dict[str, str] = {}
        self._ble_uuids: dict[str, str] = {}
        self._ips: dict[str, str] = {}
        self._ip_used: list[set[int]] = [set(), set(), set()]
        self._net = 0
        self._hosts: dict[str, str] = {}
        self._names: list[str] = []
        # Hubitat: device id (or, for a device with no id, its lower-cased name) to the new
        # id, and room key to "Room A".
        self._hub_ids: dict[int | str, int] = {}
        self._hub_rooms: dict[str, str] = {}
        for name in names or []:
            self.hostname(name)
            self._names.append(name.strip())

    # ------------------------------------------------------------------ MAC
    def mac(self, real: str) -> str:
        digits = _plain_mac(real)
        if digits in self._macs:
            return self._macs[digits]
        random = bool(int(digits[:2], 16) & 0x02)
        used = self._mac_used[random]
        if len(used) >= 256:
            raise ValueError(
                f"MAC capacity exceeded: more than 256 distinct "
                f"{'locally administered' if random else 'universally administered'} MACs"
            )
        h = hashlib.sha256(f"{self.seed}\0{digits}".encode()).digest()
        slot = h[0]
        while slot in used:
            slot = (slot + 1) % 256
        used.add(slot)
        prefix = "02:00:5e:00:53" if random else "00:00:5e:00:53"
        out = f"{prefix}:{slot:02x}"
        self._macs[digits] = out
        return out

    # ------------------------------------------------------------ Bluetooth
    def ble_address(self, real: str) -> str:
        """Map a Bluetooth address (or scanner source) to ``00:00:5e:00:53:xx``."""
        digits = _plain_mac(real)
        if digits not in self._ble_addrs:
            slot = self._ble_slot("address", digits, len(self._ble_addrs), self._ble_addrs)
            self._ble_addrs[digits] = f"00:00:5e:00:53:{slot:02x}"
        return self._ble_addrs[digits]

    def ble_uuid(self, real: str) -> str:
        """Map a UUID to ``00000000-0000-4000-8000-0000000000xx``."""
        key = str(uuid.UUID(real.strip()))
        if key not in self._ble_uuids:
            slot = self._ble_slot("uuid", key, len(self._ble_uuids), self._ble_uuids)
            self._ble_uuids[key] = _BLE_UUID_FMT.format(slot)
        return self._ble_uuids[key]

    def _ble_slot(self, what: str, key: str, used_count: int, table: dict[str, str]) -> int:
        if used_count >= 256:
            raise ValueError(f"Bluetooth {what} capacity exceeded: more than 256 distinct values")
        taken = {int(v[-2:], 16) for v in table.values()}
        slot = hashlib.sha256(f"{self.seed}\0{what}\0{key}".encode()).digest()[0]
        while slot in taken:
            slot = (slot + 1) % 256
        return slot

    def _ble_string(self, text: str) -> str:
        def sub(m: re.Match[str]) -> str:
            if m.group().lower().endswith(_BT_BASE_SUFFIX):
                return m.group()
            return self.ble_uuid(m.group())

        return _UUID_RE.sub(sub, text)

    def _ble_manufacturer_hex(self, key: str, value: str) -> str:
        low = value.lower()
        if key == _APPLE_KEY and low.startswith(_IBEACON_HEX_PREFIX) and len(low) >= 44:
            raw = low[4:36]
            new = self.ble_uuid(str(uuid.UUID(hex=raw))).replace("-", "")
            return low[:4] + new + low[36:]
        return value

    def _sub_ble_mac(self, m: re.Match[str]) -> str:
        raw = m.group()
        new = self.ble_address(raw)
        if "." in raw:
            d = new.replace(":", "")
            new = f"{d[0:4]}.{d[4:8]}.{d[8:12]}"
        elif "-" in raw:
            new = new.replace(":", "-")
        return new.upper() if raw.upper() == raw and raw.lower() != raw else new

    def _ble_text(self, text: str, *, payload: bool = False) -> str:
        """Names, then MACs, then UUIDs; a whole-string dashless UUID token unless a payload."""
        text = _MAC_RE.sub(self._sub_ble_mac, self.transform_names(text))
        if not payload and _HEX32_RE.fullmatch(text):
            new = self.ble_uuid(str(uuid.UUID(hex=text))).replace("-", "")
            return new.upper() if text.upper() == text and text.lower() != text else new
        return self._ble_string(text)

    def _ble_value(self, value: Any, *, payload: bool = False) -> Any:
        if isinstance(value, str):
            return self._ble_text(value, payload=payload)
        if isinstance(value, list):
            return [self._ble_value(v, payload=payload) for v in value]
        if isinstance(value, dict):
            return {
                (self._ble_text(k) if isinstance(k, str) else k): self._ble_value(
                    v, payload=payload
                )
                for k, v in value.items()
            }
        return value

    def _ble_raw(self, value: str) -> str:
        """Rewrite HA's ``raw`` advert hex; ``""`` if it does not parse as AD structures."""
        try:
            data = bytes.fromhex(value)
        except ValueError:
            return ""
        out = bytearray()
        i = 0
        while i < len(data):
            length = data[i]
            if length == 0:  # padding: only zeros may follow
                if any(data[i:]):
                    return ""
                out += data[i:]
                break
            end = i + 1 + length
            if end > len(data):
                return ""
            ad_type, body = data[i + 1], data[i + 2 : end]
            if ad_type == _AD_MANUFACTURER and body.startswith(_IBEACON_AD_PREFIX):
                if len(body) < len(_IBEACON_AD_PREFIX) + 16:
                    return ""
                real = str(uuid.UUID(bytes=bytes(body[4:20])))
                body = body[:4] + uuid.UUID(self.ble_uuid(real)).bytes + body[20:]
            elif ad_type in _AD_NAMES:
                try:
                    name = body.decode("utf-8")
                except UnicodeDecodeError:
                    return ""
                body = self._ble_text(name).encode("utf-8")
                if len(body) > 253:
                    return ""
            out += bytes([len(body) + 1, ad_type]) + body
            i = end
        return out.hex()

    def transform_adverts(self, adverts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rewrite a list of Home Assistant advert dicts (see the module docstring)."""
        out: list[dict[str, Any]] = []
        for adv in adverts:
            new: dict[str, Any] = {}
            for k, v in adv.items():
                if k in ("address", "source") and isinstance(v, str):
                    new[k] = self.ble_address(v)
                elif k == "raw" and isinstance(v, str):
                    new[k] = self._ble_raw(v)
                elif k == "service_data" and isinstance(v, dict):
                    new[k] = self._ble_value(v, payload=True)
                elif k == "manufacturer_data" and isinstance(v, dict):
                    new[k] = {
                        mk: self._ble_manufacturer_hex(str(mk), mv) if isinstance(mv, str) else mv
                        for mk, mv in v.items()
                    }
                else:
                    new[k] = self._ble_value(v)
            out.append(new)
        return out

    # ----------------------------------------------------------------- IPv4
    def ipv4(self, real: str) -> str:
        addr = ipaddress.IPv4Address(real.strip())
        text = str(addr)
        if any(addr in net for net in _UNCHANGED):
            for i, prefix in enumerate(_DOC_NETS):
                if text.startswith(prefix + "."):
                    self._ip_used[i].add(int(text.rsplit(".", 1)[1]))
            return text
        if text in self._ips:
            return self._ips[text]
        last = addr.packed[3]
        while self._net < len(_DOC_NETS):
            used = self._ip_used[self._net]
            free = [s for s in _SLOTS if s not in used]
            if not free:
                self._net += 1
                continue
            slot = last if last in _SLOTS and last not in used else None
            if slot is None:
                slot = next((s for s in free if s > last), free[0])
            used.add(slot)
            out = f"{_DOC_NETS[self._net]}.{slot}"
            self._ips[text] = out
            return out
        raise ValueError("IPv4 capacity exceeded: more than 762 distinct addresses")

    # ------------------------------------------------------------- hostnames
    def hostname(self, real: str) -> str:
        key = real.strip().lower()
        if key not in self._hosts:
            self._hosts[key] = f"host-{len(self._hosts) + 1}"
        return self._hosts[key]

    # ----------------------------------------------------------------- text
    def _sub_mac(self, m: re.Match[str]) -> str:
        raw = m.group()
        new = self.mac(raw)
        if "." in raw:
            d = new.replace(":", "")
            new = f"{d[0:4]}.{d[4:8]}.{d[8:12]}"
        elif "-" in raw:
            new = new.replace(":", "-")
        return new.upper() if raw.upper() == raw and raw.lower() != raw else new

    def _sub_ip(self, m: re.Match[str]) -> str:
        try:
            return self.ipv4(m.group())
        except ipaddress.AddressValueError:
            return m.group()  # e.g. 999.1.1.1 or 01.2.3.4: not an address

    def transform_names(self, text: str) -> str:
        if self._names:
            alts = "|".join(re.escape(n) for n in sorted(set(self._names), key=len, reverse=True))
            pat = re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9])", re.IGNORECASE)
            text = pat.sub(lambda m: self.hostname(m.group()), text)
        return text

    def transform_text(self, text: str) -> str:
        text = self.transform_names(text)
        text = _MAC_RE.sub(self._sub_mac, text)
        return _IPV4_RE.sub(self._sub_ip, text)

    # -------------------------------------------------------------- Hubitat
    def transform_hubitat(
        self, details: dict[str, Any], rooms: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Rewrite a Hubitat capture (the Z-Wave details and the rooms list): names, ids, and
        any MAC or IPv4 address; see the module docstring. The inputs are not changed."""
        out_details = self._hub_details(copy.deepcopy(details))
        out_rooms = self._hub_rooms_tree(copy.deepcopy(rooms))
        if not isinstance(out_details, dict) or not isinstance(out_rooms, dict):
            raise ValueError("a Hubitat payload must be a JSON object")
        return out_details, out_rooms

    def _hub_id(self, real: Any) -> Any:
        """The renumbered Hubitat device id (101, 102, ...); anything but an int is kept."""
        if not isinstance(real, int) or isinstance(real, bool):
            return real
        return self._hub_slot(real)

    def _hub_slot(self, key: int | str) -> int:
        if key not in self._hub_ids:
            self._hub_ids[key] = 101 + len(self._hub_ids)
        return self._hub_ids[key]

    def _hub_device_name(self, device_id: Any, name: Any) -> Any:
        """``Light N`` for the device, or for a name that has no device id behind it."""
        if not isinstance(name, str) or not name:
            return name
        if isinstance(device_id, int) and not isinstance(device_id, bool):
            return f"Light {self._hub_slot(device_id) - 100}"
        return f"Light {self._hub_slot(name.strip().lower()) - 100}"

    def _hub_room_name(self, key: Any, name: Any) -> Any:
        if not isinstance(name, str) or not name:
            return name
        ident = str(key if key is not None else name.strip().lower())
        if ident not in self._hub_rooms:
            n, letters = len(self._hub_rooms), ""
            while True:
                letters = chr(ord("A") + n % 26) + letters
                n = n // 26 - 1
                if n < 0:
                    break
            self._hub_rooms[ident] = f"Room {letters}"
        return self._hub_rooms[ident]

    def _hub_text(self, value: Any) -> Any:
        """Every string the structure walk did not recognize: names, MACs, and IPv4."""
        if isinstance(value, str):
            return self.transform_text(value)
        if isinstance(value, list):
            return [self._hub_text(v) for v in value]
        if isinstance(value, dict):
            return {self._hub_text(k): self._hub_text(v) for k, v in value.items()}
        return value

    def _hub_details(self, details: Any) -> Any:
        if not isinstance(details, dict):
            return details
        out: dict[str, Any] = {}
        for key, value in details.items():
            if key == "nodes" and isinstance(value, list):
                out[key] = [self._hub_node(n) for n in value]
            elif key == "zwDevices" and isinstance(value, dict):
                out[key] = {
                    self._hub_text(k): self._hub_zw_device(v) if isinstance(v, dict) else v
                    for k, v in value.items()
                }
            else:
                out[key] = self._hub_text(value)
        return out

    def _hub_node(self, node: Any) -> Any:
        if not isinstance(node, dict):
            return self._hub_text(node)
        device_id = node.get("deviceId")
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "deviceId":
                out[key] = self._hub_id(value)
            elif key == "deviceName":
                out[key] = self._hub_device_name(device_id, value)
            else:
                out[key] = self._hub_text(value)
        return out

    def _hub_zw_device(self, dev: dict[str, Any]) -> dict[str, Any]:
        device_id = dev.get("id")
        out: dict[str, Any] = {}
        for key, value in dev.items():
            if key == "id":
                out[key] = self._hub_id(value)
            elif key in ("name", "label", "displayName"):
                out[key] = self._hub_device_name(device_id, value)
            else:
                out[key] = self._hub_text(value)
        return out

    def _hub_rooms_tree(self, node: Any) -> Any:
        if isinstance(node, list):
            return [self._hub_rooms_tree(v) for v in node]
        if not isinstance(node, dict):
            return self._hub_text(node)
        key = node.get("key")
        kind = str(key).split("-", 1)[0] if isinstance(key, str) and "-" in key else ""
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "key" and kind == "DEV" and isinstance(v, str):
                raw = v.split("-", 1)[1]
                out[k] = f"DEV-{self._hub_id(int(raw))}" if raw.isdigit() else self._hub_text(v)
            elif k == "data" and isinstance(v, dict) and kind in ("DEV", "ROOM"):
                out[k] = self._hub_data(kind, key, v)
            else:
                out[k] = self._hub_rooms_tree(v)
        return out

    def _hub_data(self, kind: str, key: str, data: dict[str, Any]) -> dict[str, Any]:
        raw = key.split("-", 1)[1]
        device_id = data.get("id", int(raw) if raw.isdigit() else None)
        out: dict[str, Any] = {}
        for k, v in data.items():
            if k == "name" and kind == "DEV":
                out[k] = self._hub_device_name(device_id, v)
            elif k == "name":
                out[k] = self._hub_room_name(key, v)
            elif k == "id" and kind == "DEV":
                out[k] = self._hub_id(v)
            else:
                out[k] = self._hub_text(v)
        return out


def _read_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a Hubitat payload must be a JSON object")
    return data


def _hubitat(args: argparse.Namespace, names: list[str]) -> int:
    details_file, rooms_file = args.hubitat
    try:
        details, rooms = _read_object(details_file), _read_object(rooms_file)
        out_details, out_rooms = Anonymizer(args.seed, names).transform_hubitat(details, rooms)
    except ValueError as exc:  # includes json.JSONDecodeError
        print(f"anonymize: {exc}", file=sys.stderr)
        return 1
    outputs = (
        (args.out_dir / "hubitat_zwave_details.json", out_details),
        (args.out_dir / "hubitat_rooms.json", out_rooms),
    )
    if any(path.resolve() in (details_file.resolve(), rooms_file.resolve()) for path, _ in outputs):
        print("anonymize: --out-dir would overwrite a capture file", file=sys.stderr)
        return 1
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for path, payload in outputs:
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rewrite a capture into documentation-range values.")
    ap.add_argument("--seed", required=True, help="salt for the stable MAC mapping")
    ap.add_argument("--names", type=Path, help="file of real hostnames, one per line")
    ap.add_argument(
        "--ble",
        action="store_true",
        help="in_file is a JSON list of Home Assistant Bluetooth advert dicts",
    )
    ap.add_argument(
        "--hubitat",
        nargs=2,
        metavar=("DETAILS_FILE", "ROOMS_FILE"),
        type=Path,
        help="rewrite the two Hubitat payloads (zwaveDetails and roomsList); needs --out-dir",
    )
    ap.add_argument("--out-dir", type=Path, help="where --hubitat writes its two files")
    ap.add_argument("in_file", type=Path, nargs="?")
    args = ap.parse_args(argv)
    if (args.hubitat is None) != (args.out_dir is None):
        ap.error("--hubitat and --out-dir go together")
    if (args.hubitat is None) == (args.in_file is None):
        ap.error("give either in_file or --hubitat DETAILS_FILE ROOMS_FILE")
    try:
        names: list[str] = []
        if args.names is not None:
            names = [ln.strip() for ln in args.names.read_text().splitlines() if ln.strip()]
        if args.hubitat is not None:
            return _hubitat(args, names)
        text = args.in_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"anonymize: {exc}", file=sys.stderr)
        return 1
    try:
        anon = Anonymizer(args.seed, names)
        if args.ble:
            data = json.loads(text)
            if not isinstance(data, list) or not all(isinstance(d, dict) for d in data):
                raise ValueError("--ble expects a JSON list of advert objects")
            out = json.dumps(anon.transform_adverts(data), indent=1) + "\n"
        else:
            out = anon.transform_text(text)
    except ValueError as exc:  # includes json.JSONDecodeError
        print(f"anonymize: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
