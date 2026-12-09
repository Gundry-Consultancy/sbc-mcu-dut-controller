"""Board identity for ESP DUTs: the chip type + factory MAC esptool reports.

A bench port can end up holding a different board than its device record says
(a re-cabled hub, two boards swapped during a survey). Flashing it would put
the wrong firmware, and the job's secrets, on someone else's board. So before
any erase / flash / secrets write over esptool, firmware-bench reads the
chip's MAC on the host that owns the port and compares it with the record's
``mac`` (and ``chip``, when set). See ``bench_stages._ensure_board_identity``
and :func:`resolve_identity_mode` (job ``params.verify_identity``).

Everything here is pure (no I/O) so it is unit-testable without a bench.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# "Chip is ESP32-S3 (revision v0.2)" (esptool v4) / "Chip type: ESP32-S3 (QFN56)"
# (v5) / "Detecting chip type... ESP32-S3". Must start with ESP, so warnings that
# merely mention a chip are never taken for it.
_CHIP_RE = re.compile(
    r"(?:Chip is|Chip type:|Detecting chip type\.*:?)\s+(ESP[\w\-]+)", re.IGNORECASE
)
# esptool prints the factory MAC as "MAC: aa:bb:..." (v4) or "MAC:   aa:bb:..." (v5).
# Chips with an 802.15.4 radio (C5 / C6 / H2) print "BASE MAC: <6 bytes>",
# "MAC_EXT: ff:fe" and "MAC: <8-byte EUI-64>"; the 6-byte base MAC is the identity.
_BASE_MAC_RE = re.compile(r"^\s*BASE MAC:\s+([0-9a-fA-F:]{17})\s*$", re.MULTILINE)
_MAC_RE = re.compile(r"^\s*MAC:\s+((?:[0-9a-fA-F]{2}:){5,7}[0-9a-fA-F]{2})\s*$", re.MULTILINE)


def normalize_mac(value: Any) -> str | None:
    """Canonical ``aa:bb:cc:dd:ee:ff`` (lowercase), or None for an empty value.

    Accepts ``:``, ``-`` or ``.`` separators or none (``A0B1C2D3E4F5``, as USB
    serials often print it). An 8-byte EUI-64 with ``ff:fe`` in the middle (what
    esptool shows as ``MAC:`` on C5 / C6 / H2) folds back to its 6-byte base MAC.
    Raises ``ValueError`` for anything else.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    hexdigits = re.sub(r"[:\-.\s]", "", text)
    if not re.fullmatch(r"[0-9a-f]+", hexdigits):
        raise ValueError(f"not a MAC address: {value!r}")
    if len(hexdigits) == 16 and hexdigits[6:10] == "fffe":
        hexdigits = hexdigits[:6] + hexdigits[10:]
    if len(hexdigits) != 12:
        raise ValueError(f"not a MAC address (need 6 bytes): {value!r}")
    return ":".join(hexdigits[i : i + 2] for i in range(0, 12, 2))


#: esptool ``--chip`` families, longest first so ``esp32c61`` wins over
#: ``esp32c6`` and every ``esp32xN`` over plain ``esp32``.
CHIP_FAMILIES = tuple(
    sorted(
        (
            "esp8266", "esp32", "esp32s2", "esp32s3", "esp32s31", "esp32c2", "esp32c3",
            "esp32c5", "esp32c6", "esp32c61", "esp32h2", "esp32h21", "esp32h4", "esp32p4",
        ),
        key=len,
        reverse=True,
    )
)


def normalize_chip(value: Any) -> str | None:
    """esptool's ``--chip`` family (``esp32s3``) for what esptool or a record says.

    esptool names the part, not the family: ``ESP32-D0WD-V3``,
    ``ESP32-PICO-V3-02``, ``ESP32-S2FNR2``, ``ESP32-S3 (QFN56)``, ``ESP8266EX``.
    The first word is reduced to its family by the longest known prefix, so a
    record can say ``ESP32``, ``esp32-c6`` or ``ESP32-S3`` and match. An unknown
    name is kept as its lowercase alphanumerics. None when empty or ``auto``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() == "auto":
        return None
    word = re.sub(r"[^0-9a-z]", "", text.split()[0].lower())
    for family in CHIP_FAMILIES:
        if word.startswith(family):
            return family
    return word or None


def parse_chip(text: str) -> str | None:
    """Chip family from esptool output, as ``--chip`` spelling, or None."""
    m = _CHIP_RE.search(text or "")
    return normalize_chip(m.group(1)) if m else None


def parse_base_mac(text: str) -> str | None:
    """The 6-byte factory MAC from esptool output (``BASE MAC:`` first), or None."""
    text = text or ""
    m = _BASE_MAC_RE.search(text)
    if m:
        return normalize_mac(m.group(1))
    for m in _MAC_RE.finditer(text):
        try:
            return normalize_mac(m.group(1))
        except ValueError:
            continue
    return None


#: Verdicts of :func:`compare_identity`.
MATCH = "match"
MISMATCH = "mismatch"
UNRECORDED = "unrecorded"  # the record has no MAC: log it, continue
UNREADABLE = "unreadable"  # esptool printed no MAC


@dataclass
class IdentityCheck:
    """One board-identity read and its comparison with the device record."""

    port: str
    observed_mac: str | None
    observed_chip: str | None
    expected_mac: str | None
    expected_chip: str | None
    verdict: str
    detail: str

    def as_dict(self, device_id: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {
            "device_id": device_id,
            "port": self.port,
            "verdict": self.verdict,
            "observed": {"mac": self.observed_mac, "chip": self.observed_chip},
            "recorded": {"mac": self.expected_mac, "chip": self.expected_chip},
            "detail": self.detail,
        }
        if self.verdict == UNRECORDED and device_id and self.observed_mac:
            patch: dict[str, str] = {"mac": self.observed_mac}
            if self.observed_chip and not self.expected_chip:
                patch["chip"] = self.observed_chip
            out["record_with"] = {
                "method": "PATCH",
                "path": f"/v1/devices/{device_id}",
                "json": patch,
            }
        return out


def compare_identity(
    *,
    port: str,
    text: str,
    expected_mac: Any = None,
    expected_chip: Any = None,
) -> IdentityCheck:
    """Compare esptool output from *port* with the record's MAC / chip.

    A recorded chip that differs from the observed one is a mismatch even when
    no MAC is recorded. The wrong-board detail reads
    ``wrong board at <port>: expected <mac>, saw <mac>``.
    """
    return compare_observed(
        port=port,
        observed_mac=parse_base_mac(text),
        observed_chip=parse_chip(text),
        expected_mac=expected_mac,
        expected_chip=expected_chip,
    )


def compare_observed(
    *,
    port: str,
    observed_mac: str | None,
    observed_chip: str | None,
    expected_mac: Any = None,
    expected_chip: Any = None,
) -> IdentityCheck:
    """:func:`compare_identity` for values already read (e.g. a USB iSerial)."""
    obs_mac = normalize_mac(observed_mac)
    obs_chip = normalize_chip(observed_chip)
    exp_mac = normalize_mac(expected_mac)
    exp_chip = normalize_chip(expected_chip)

    def _result(verdict: str, detail: str) -> IdentityCheck:
        return IdentityCheck(
            port=port,
            observed_mac=obs_mac,
            observed_chip=obs_chip,
            expected_mac=exp_mac,
            expected_chip=exp_chip,
            verdict=verdict,
            detail=detail,
        )

    if exp_mac and obs_mac and exp_mac != obs_mac:
        return _result(MISMATCH, f"wrong board at {port}: expected {exp_mac}, saw {obs_mac}")
    if exp_chip and obs_chip and exp_chip != obs_chip:
        return _result(
            MISMATCH, f"wrong board at {port}: expected chip {exp_chip}, saw {obs_chip}"
        )
    if obs_mac is None:
        return _result(UNREADABLE, f"esptool printed no MAC for the board at {port}")
    if exp_mac is None:
        return _result(
            UNRECORDED,
            f"board at {port} is {obs_chip or 'an ESP chip'} with MAC {obs_mac}; "
            "the device record has no MAC yet",
        )
    return _result(MATCH, f"board identity OK at {port}: {obs_mac} ({obs_chip or 'chip ?'})")


#: ``params.verify_identity`` values (see :func:`resolve_identity_mode`).
IDENTITY_MODES = ("auto", "enforce", "observe", "off")


def resolve_identity_mode(value: Any, recorded_mac: Any) -> str:
    """The identity-check mode a job runs with: ``enforce``, ``observe`` or ``off``.

    * ``auto`` (also unset): ``enforce`` when the device record has a MAC, else
      ``off`` (no extra esptool session for a board nobody has recorded yet);
    * ``enforce``: read the board, fail on a mismatch (or on no readable MAC
      when one is recorded);
    * ``observe``: read the board, log it and write ``identity.json``, never fail;
    * ``off``: no read.

    ``True`` / ``False`` mean ``enforce`` / ``off``. Raises ``ValueError`` for
    anything else.
    """
    if value is None or value == "":
        value = "auto"
    elif value is True:
        value = "enforce"
    elif value is False:
        value = "off"
    mode = str(value).strip().lower()
    if mode not in IDENTITY_MODES:
        raise ValueError(
            f"verify_identity must be one of {', '.join(IDENTITY_MODES)} (got {value!r})"
        )
    if mode == "auto":
        return "enforce" if str(recorded_mac or "").strip() else "off"
    return mode
