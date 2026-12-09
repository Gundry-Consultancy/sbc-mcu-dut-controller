"""Which WipperSnapper device a broker check-in belongs to.

The per-job protoMQ broker is anonymous, so any board on the bench whose
``secrets.json`` still points at the broker host joins every job's broker. A
check-in watcher must therefore accept only the DUT under test: the job's own
IO username (the topic prefix) and, where known, the DUT's board id and MAC.

WipperSnapper builds its device uid from the board id and the last three MAC
bytes (``generateDeviceUID`` in Adafruit_Wippersnapper_Arduino, v1 and v2)::

    "%02d%02d%02d" % (mac[5], mac[4], mac[3])  -> itoa(atoi(...))
    v2 uid = BOARD_ID + that                    e.g. metroesp32s2114186218
    v1 uid = "io-wipper-" + BOARD_ID + that     e.g. io-wipper-metroesp32s2114186218

Both values are printed in the DUT's ``wipper_boot_out.txt`` (``Board ID:`` and
``MAC Address:``), which ``print_boot_log`` reads from the DUT's own MSC drive.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

V1_UID_PREFIX = "io-wipper-"
#: protoMQ publishes its connected-client list here (not retained).
STATE_CLIENTS_TOPIC = "state/clients"

_BOARD_RE = re.compile(r"^Board ID:\s*(\S+)\s*$", re.MULTILINE)
_MAC_RE = re.compile(r"^MAC Address:\s*([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})\s*$", re.MULTILINE)

#: Callback a watcher uses to report a check-in it ignored: (uid, reason).
RejectFn = Callable[[str, str], None]
#: Callback a ``fresh_only`` watcher uses to report the DUT's uid in a
#: ``state/clients`` list, which it may not accept (the session may predate the
#: DUT's last reset): (uid).
StaleFn = Callable[[str], None]


def parse_mac(mac: str) -> tuple[int, ...] | None:
    """``"60:55:F9:DA:BA:72"`` (or ``-`` separated, or 12 bare hex) -> 6 ints."""
    hexs = re.sub(r"[^0-9A-Fa-f]", "", mac or "")
    if len(hexs) != 12:
        return None
    return tuple(int(hexs[i : i + 2], 16) for i in range(0, 12, 2))


def same_mac(a: str, b: str) -> bool | None:
    """True if *a* and *b* are the same MAC, in either byte order; None if either is unparsable.

    WiFiNINA / AirLift radios report the MAC reversed, so a MAC recorded from
    another tool may be in the other order.
    """
    pa, pb = parse_mac(a), parse_mac(b)
    if pa is None or pb is None:
        return None
    return pa == pb or pa == tuple(reversed(pb))


def mac_uid_suffixes(mac: str) -> set[str]:
    """The uid suffix(es) WipperSnapper derives from *mac*.

    The firmware uses the last three bytes, reversed. Both byte orders are
    returned because some radios (WiFiNINA / AirLift) report the MAC reversed,
    so a MAC recorded elsewhere may be in the other order. The chance that a
    different board matches either suffix is negligible.
    """
    b = parse_mac(mac)
    if b is None:
        return set()
    out = set()
    for x, y, z in ((b[5], b[4], b[3]), (b[0], b[1], b[2])):
        out.add(str(int(f"{x:02d}{y:02d}{z:02d}")))
    return out


def parse_boot_out(text: str) -> tuple[str, str]:
    """``(board_id, mac)`` from a ``wipper_boot_out.txt``; ``""`` for a missing one."""
    board = _BOARD_RE.search(text or "")
    mac = _MAC_RE.search(text or "")
    return (board.group(1) if board else "", mac.group(1) if mac else "")


@dataclass(frozen=True)
class CheckinExpectation:
    """What the DUT under test looks like on the broker. Empty fields are unknown.

    ``board_id`` is a WipperSnapper ``BOARD_ID`` (``metroesp32s2``), not a PIO
    env / topology ``build_target`` (``adafruit_metro_esp32s2``).
    """

    board_id: str = ""
    mac: str = ""
    uid: str = ""

    @property
    def known(self) -> bool:
        return bool(self.board_id or self.mac or self.uid)

    def describe(self) -> str:
        parts = [f"{k}={v}" for k, v in (
            ("uid", self.uid), ("board", self.board_id), ("mac", self.mac)
        ) if v]
        return " ".join(parts) or "user only"

    def mismatch(self, uid: str) -> str | None:
        """``None`` if *uid* (v1 ``io-wipper-…`` or v2) may be the DUT, else why not."""
        if self.uid:
            want = self.uid[len(V1_UID_PREFIX):] if self.uid.startswith(V1_UID_PREFIX) else self.uid
            if _bare(uid) != want:
                return f"uid is not the expected {self.uid}"
            return None
        bare = _bare(uid)
        suffix = ""
        if self.board_id:
            # The rest after the board id must be the numeric MAC part, so a
            # shorter board id (feather-esp32s3) never accepts a longer one
            # (feather-esp32s3-reverse-tft...).
            if not bare.startswith(self.board_id) or not bare[len(self.board_id):].isdigit():
                return f"board is not the expected {self.board_id}"
            suffix = bare[len(self.board_id):]
        if self.mac:
            wanted = mac_uid_suffixes(self.mac)
            if wanted:
                if suffix:
                    ok = suffix in wanted
                else:
                    ok = any(bare.endswith(s) for s in wanted)
                if not ok:
                    return f"MAC part does not match the expected MAC {self.mac}"
        return None


def _bare(uid: str) -> str:
    return uid[len(V1_UID_PREFIX):] if uid.startswith(V1_UID_PREFIX) else uid


def uids_from_state_clients(payload: bytes | str, prefix: str) -> list[str]:
    """Device uids already connected under *prefix*, from protoMQ ``state/clients``.

    protoMQ publishes the client list (``[{"id", "subscriptions": [...]}]``) on
    ``state/clients`` whenever a client connects or subscribes, including the
    watcher's own subscribe, so a DUT that checked in before the watcher
    started still shows up. *prefix* is ``<user>/ws-b2d/`` (v2) or
    ``<user>/wprsnpr/`` (v1); the uid is the next topic level.

    The list carries no connect time. A broker keeps a dead client listed until
    its keepalive expires, so after the DUT was reset an entry may be the DUT's
    old session; watchers built with ``fresh_only`` therefore ignore this list.
    """
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = data.get("clients", [])
    uids: list[str] = []
    for client in data if isinstance(data, list) else []:
        if not isinstance(client, dict):
            continue
        for sub in client.get("subscriptions") or []:
            if not isinstance(sub, str) or not sub.startswith(prefix):
                continue
            uid = sub[len(prefix):].split("/", 1)[0]
            if uid and uid not in ("info", "#", "+") and uid not in uids:
                uids.append(uid)
    return uids
