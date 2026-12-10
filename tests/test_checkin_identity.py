"""Check-in watchers accept only the DUT under test (bench smoke 2026-12-09, S2 rerun).

Job f0cf798c: the Metro ESP32-S2 under test never checked in, but the Feather
ESP32-S3 Reverse TFT, still holding another job's ``hilsmoke`` secrets for the
same broker host, did. The v2 watcher subscribed to ``#`` and took the first uid
it saw, so ``verify_checkin`` passed with the revtft's uid and both injects went
to ``hils2r/ws-b2d/feather-esp32s3-reverse-tft3211206``. A false pass.

The fake broker below delivers every scripted message whatever the subscription
(the old ``#`` behaviour), so these tests check the in-code filter as well as
the subscribed topics.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

import hil_controller.adapters.ws_i2c_inject as v2mod
import hil_controller.adapters.ws_signal_inject as v1mod
from hil_controller.adapters.bench_stages import (
    BenchContext,
    StageError,
    _checkin_expectation,
    run_stages,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.ws_checkin_identity import (
    CheckinExpectation,
    mac_uid_suffixes,
    parse_boot_out,
    uids_from_state_clients,
)
from hil_controller.adapters.ws_i2c_inject import WsI2cProbeInjector
from hil_controller.adapters.ws_signal_inject import WsSignalInjector
from tests.test_checkin_freshness import CHECKIN, I2C_EVENT

# The two boards from the S2 rerun (MACs and board ids from their wipper_boot_out.txt).
REVTFT_BOARD, REVTFT_MAC = "feather-esp32s3-reverse-tft", "70:04:1D:CE:0B:20"
METRO_BOARD, METRO_MAC = "metroesp32s2", "60:55:F9:DA:BA:72"
REVTFT_UID = "feather-esp32s3-reverse-tft3211206"  # the uid job f0cf798c actually saw
METRO_UID = "metroesp32s2114186218"

METRO_BOOT_OUT = (
    "Adafruit.io WipperSnapper\nFirmware Version: 2.0.0-alpha.1+388283b5.830\n"
    "Protobuf Bundle Version: 2.0.0-alpha.6\nBoard ID: metroesp32s2\n"
    "MAC Address: 60:55:F9:DA:BA:72\nESP-IDF Version: v5.5.6-436-ga45de8ccca1\n"
    "Please edit the secrets.json file. Then, reset your board."
)

METRO = CheckinExpectation(board_id=METRO_BOARD, mac=METRO_MAC)


# --------------------------------------------------------------------------- #
# Identity                                                                     #
# --------------------------------------------------------------------------- #
def test_uid_suffix_matches_the_firmware_derivation() -> None:
    assert "3211206" in mac_uid_suffixes(REVTFT_MAC)
    assert "114186218" in mac_uid_suffixes(METRO_MAC)
    assert mac_uid_suffixes("not a mac") == set()


def test_parse_boot_out() -> None:
    assert parse_boot_out(METRO_BOOT_OUT) == (METRO_BOARD, METRO_MAC)
    assert parse_boot_out("Please edit the secrets.json file") == ("", "")


def test_expectation_v2_and_v1_uids() -> None:
    assert METRO.mismatch(METRO_UID) is None
    assert METRO.mismatch("io-wipper-" + METRO_UID) is None  # v1 form
    assert "board" in (METRO.mismatch(REVTFT_UID) or "")
    # Same board id, another board's MAC: still not the DUT.
    assert "MAC" in (METRO.mismatch("metroesp32s2999") or "")
    assert CheckinExpectation(mac=REVTFT_MAC).mismatch(REVTFT_UID) is None
    assert CheckinExpectation().mismatch(REVTFT_UID) is None  # unknown: user filter only
    assert CheckinExpectation(uid=METRO_UID).mismatch("io-wipper-" + METRO_UID) is None
    assert CheckinExpectation(uid=METRO_UID).mismatch(REVTFT_UID) is not None


def test_shorter_board_id_does_not_accept_a_longer_one() -> None:
    feather = CheckinExpectation(board_id="feather-esp32s3")
    assert feather.mismatch("feather-esp32s33211206") is None
    assert feather.mismatch(REVTFT_UID) is not None
    qtpy = CheckinExpectation(board_id="qtpy-esp32s3")
    assert qtpy.mismatch("qtpy-esp32s3-n4r21234") is not None


def test_state_clients_uids() -> None:
    payload = json.dumps([
        {"id": "aedes_x/0", "subscriptions": ["#"]},
        {"id": "io-wipper-" + REVTFT_UID, "subscriptions": [f"hilsmoke/ws-b2d/{REVTFT_UID}"]},
        {"id": "io-wipper-" + METRO_UID, "subscriptions": [f"hils2r/ws-b2d/{METRO_UID}"]},
    ])
    assert uids_from_state_clients(payload, "hils2r/ws-b2d/") == [METRO_UID]
    assert uids_from_state_clients(payload, "hilsmoke/ws-b2d/") == [REVTFT_UID]
    assert uids_from_state_clients(b"not json", "x/") == []


# --------------------------------------------------------------------------- #
# Fake broker                                                                  #
# --------------------------------------------------------------------------- #
class _Msg:
    def __init__(self, topic: str, payload: bytes = b"\x0a\x00", retain: bool = False) -> None:
        self.topic = topic
        self.payload = payload
        self.retain = retain


class _FakeBroker:
    """Delivers every scripted message to every client, whatever it subscribed."""

    def __init__(self, messages: list[_Msg]) -> None:
        self.messages = messages
        self.subscriptions: list[str] = []
        broker = self

        class _Client:
            def __init__(self, **_kw: Any) -> None:
                self.messages = self._gen()

            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

            async def subscribe(self, topic: str) -> None:
                broker.subscriptions.append(topic)

            async def _gen(self) -> Any:
                for m in broker.messages:
                    yield m
                await asyncio.Event().wait()  # then silence, until the watcher times out

        self.Client = _Client


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(messages: list[_Msg]) -> _FakeBroker:
        fake = _FakeBroker(messages)
        for mod in (v1mod, v2mod):
            monkeypatch.setattr(mod, "aiomqtt", fake, raising=False)
            monkeypatch.setattr(mod, "_AIOMQTT_AVAILABLE", True)
        return fake

    return install


def _clients(*pairs: tuple[str, str]) -> _Msg:
    """A protoMQ state/clients message: (client uid, subscribed topic) pairs."""
    body = [{"id": "aedes_w/1", "subscriptions": ["#"]}] + [
        {"id": f"io-wipper-{uid}", "subscriptions": [sub]} for uid, sub in pairs
    ]
    return _Msg("state/clients", json.dumps(body).encode())


# --------------------------------------------------------------------------- #
# v2 watcher                                                                   #
# --------------------------------------------------------------------------- #
async def test_v2_picks_the_dut_and_ignores_another_user_and_board(broker) -> None:
    fake = broker([
        _Msg(f"hilsmoke/ws-d2b/{REVTFT_UID}"),  # the revtft, another job's user
        _Msg(f"hilsmoke/ws-b2d/{REVTFT_UID}"),
        _Msg(f"hils2r/ws-b2d/{REVTFT_UID}"),  # an echo of our own inject: never a check-in
        _Msg(f"hils2r/ws-d2b/{METRO_UID}"),
    ])
    rejected: list[str] = []
    inj = WsI2cProbeInjector(
        broker_host="b", io_username="hils2r", expect=METRO,
        on_reject=lambda uid, why: rejected.append(uid),
    )
    assert await inj.wait_for_checkin(timeout=2, settle_s=0) == METRO_UID
    assert "#" not in fake.subscriptions
    assert "hils2r/ws-d2b/#" in fake.subscriptions
    assert rejected == []  # other users' traffic is never even a candidate


async def test_v2_same_user_different_board_is_rejected(broker) -> None:
    broker([_Msg(f"hils2r/ws-d2b/{REVTFT_UID}"), _Msg(f"hils2r/ws-d2b/{METRO_UID}")])
    rejected: list[str] = []
    inj = WsI2cProbeInjector(
        broker_host="b", io_username="hils2r", expect=METRO,
        on_reject=lambda uid, why: rejected.append(uid),
    )
    assert await inj.wait_for_checkin(timeout=2, settle_s=0) == METRO_UID
    assert rejected == [REVTFT_UID]


async def test_v2_times_out_when_only_the_wrong_device_checks_in(broker) -> None:
    # The S2 rerun: the revtft under the job's user or another one, the Metro never.
    broker([
        _Msg(f"hilsmoke/ws-d2b/{REVTFT_UID}"),
        _Msg(f"hils2r/ws-d2b/{REVTFT_UID}"),
        _Msg(f"hils2r/ws-b2d/{REVTFT_UID}"),
    ])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r", expect=METRO)
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None


async def test_v2_wrong_user_rejected_even_without_identity(broker) -> None:
    broker([_Msg(f"hilsmoke/ws-d2b/{REVTFT_UID}")])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r")
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None


async def test_v2_counts_an_earlier_checkin_only_if_it_matches(broker) -> None:
    # Both boards connected before the watcher subscribed; protoMQ lists them.
    broker([_clients(
        (REVTFT_UID, f"hils2r/ws-b2d/{REVTFT_UID}"),
        (METRO_UID, f"hils2r/ws-b2d/{METRO_UID}"),
    )])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r", expect=METRO)
    assert await inj.wait_for_checkin(timeout=2, settle_s=0) == METRO_UID

    broker([_clients((REVTFT_UID, f"hils2r/ws-b2d/{REVTFT_UID}"))])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r", expect=METRO)
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None


# --------------------------------------------------------------------------- #
# v1 watcher                                                                   #
# --------------------------------------------------------------------------- #
V1_DONE = "signals/device/pinConfigComplete"


async def test_v1_picks_the_dut_and_ignores_the_other_board(broker) -> None:
    fake = broker([
        _Msg(f"hilsmoke/wprsnpr/io-wipper-{REVTFT_UID}/{V1_DONE}"),  # other user
        _Msg(f"hils2r/wprsnpr/io-wipper-{REVTFT_UID}/{V1_DONE}"),  # same user, other board
        _Msg(f"hils2r/wprsnpr/io-wipper-{METRO_UID}/{V1_DONE}"),
    ])
    rejected: list[str] = []
    inj = WsSignalInjector(
        broker_host="b", io_username="hils2r", expect=METRO,
        on_reject=lambda uid, why: rejected.append(uid),
    )
    assert await inj.wait_for_checkin(timeout=2, settle_s=0) == f"io-wipper-{METRO_UID}"
    assert "hils2r/wprsnpr/#" in fake.subscriptions and "#" not in fake.subscriptions
    assert rejected == [f"io-wipper-{REVTFT_UID}"]


async def test_v1_timeout_never_falls_back_to_the_wrong_device(broker) -> None:
    # The v1 watcher returns the last uid it learned on timeout; that must only
    # ever be a matching one.
    broker([
        _Msg(f"hils2r/wprsnpr/io-wipper-{REVTFT_UID}/{V1_DONE}"),
        _Msg(f"hils2r/wprsnpr/io-wipper-{REVTFT_UID}/signals/device/x"),
        _clients((REVTFT_UID, f"hils2r/wprsnpr/io-wipper-{REVTFT_UID}/signals/broker/#")),
    ])
    inj = WsSignalInjector(broker_host="b", io_username="hils2r", expect=METRO)
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None


async def test_v1_earlier_connection_is_a_fallback_uid_if_it_matches(broker) -> None:
    broker([_clients((f"io-wipper-{METRO_UID}", f"hils2r/wprsnpr/io-wipper-{METRO_UID}/x/#"))])
    inj = WsSignalInjector(broker_host="b", io_username="hils2r", expect=METRO)
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) == f"io-wipper-{METRO_UID}"


# --------------------------------------------------------------------------- #
# verify_checkin stage                                                         #
# --------------------------------------------------------------------------- #
def _ctx(lines: list[str], **kw: Any) -> BenchContext:
    transport = AsyncMock()
    return BenchContext(
        dut_transport=transport,
        hub_transport=transport,
        flash_serial_port="/dev/ttyACM0",
        artifact=Artifact(path="/tmp/fw.bin", kind="combined_bin", offset=0),
        emit=lines.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        secrets={"IO_USERNAME": "hils2r"},
        **kw,
    )


@pytest.mark.parametrize("proto", ["v2", "auto"])
async def test_verify_checkin_fails_when_only_the_wrong_device_checks_in(broker, proto) -> None:
    broker([
        _Msg(f"hilsmoke/ws-d2b/{REVTFT_UID}"),
        _Msg(f"hils2r/ws-d2b/{REVTFT_UID}"),
        _Msg(f"hils2r/wprsnpr/io-wipper-{REVTFT_UID}/{V1_DONE}"),
    ])
    lines: list[str] = []
    ctx = _ctx(lines, dut_board_id=METRO_BOARD, dut_mac=METRO_MAC)
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages(
            [{"type": "verify_checkin", "proto": proto, "checkin_timeout_s": 0.3}], ctx
        )
    assert any(ln.startswith("CHECKIN_VERDICT ok=false") for ln in lines)
    assert any("ignoring" in ln and REVTFT_UID in ln for ln in lines)
    assert ctx.protomq_uid == "" and ctx.protomq_uid_v1 == ""
    assert ctx.protomq_io_user == ""


async def test_verify_checkin_soft_still_reports_false(broker) -> None:
    broker([_Msg(f"hils2r/ws-d2b/{REVTFT_UID}")])
    lines: list[str] = []
    ctx = _ctx(lines, dut_board_id=METRO_BOARD, dut_mac=METRO_MAC)
    await run_stages(
        [{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 0.3, "soft": True}], ctx
    )
    verdict = next(ln for ln in lines if ln.startswith("CHECKIN_VERDICT"))
    assert "ok=false" in verdict and f"ignored={REVTFT_UID}" in verdict
    assert ctx.protomq_uid == ""


async def test_verify_checkin_takes_the_dut_and_injects_reuse_its_uid(broker) -> None:
    broker([_Msg(f"hils2r/ws-d2b/{REVTFT_UID}"), _Msg(f"hils2r/ws-d2b/{METRO_UID}")])
    lines: list[str] = []
    ctx = _ctx(lines, dut_board_id=METRO_BOARD, dut_mac=METRO_MAC)
    await run_stages([{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 5}], ctx)
    assert any(f"CHECKIN_VERDICT ok=true uid={METRO_UID}" in ln for ln in lines)
    assert ctx.protomq_uid == METRO_UID


async def test_expectation_sources_and_precedence() -> None:
    lines: list[str] = []
    ctx = _ctx(lines, device={"id": "x", "ws_board_id": "qtpy-esp32s3", "mac_address": "aa"})
    assert _checkin_expectation(ctx, {}) == CheckinExpectation(board_id="qtpy-esp32s3", mac="aa")
    # The DUT's own boot_out agrees with the record: it is used.
    ctx = _ctx(lines, device={"id": "x", "ws_board_id": METRO_BOARD, "mac": METRO_MAC})
    ctx.dut_board_id, ctx.dut_mac = METRO_BOARD, METRO_MAC  # read from the DUT's own boot_out
    assert _checkin_expectation(ctx, {}) == METRO
    stage = {"expect_board_id": "b", "expect_mac": "m", "expect_uid": "u"}
    assert _checkin_expectation(ctx, stage) == CheckinExpectation(board_id="b", mac="m", uid="u")
    assert not _checkin_expectation(ctx, {"match_identity": False}).known
    # build_target is a PIO env name, not a WipperSnapper board id: never used.
    ctx2 = _ctx(lines, device={"id": "y", "build_target": "adafruit_metro_esp32s2"})
    assert not _checkin_expectation(ctx2, {}).known


def test_boot_out_identity_must_match_the_record() -> None:
    # #49: the QT Py's msc_filter pointed at the eInk QT Py's drive. Its
    # boot_out must not silently replace the record's identity.
    lines: list[str] = []
    ctx = _ctx(
        lines, msc_filter="usb-0:1.2:",
        device={"id": "metro", "ws_board_id": METRO_BOARD, "mac": METRO_MAC},
    )
    ctx.dut_board_id, ctx.dut_mac = REVTFT_BOARD, REVTFT_MAC
    with pytest.raises(StageError) as err:
        _checkin_expectation(ctx, {})
    msg = str(err.value)
    assert f"boot_out identity board={REVTFT_BOARD} mac={REVTFT_MAC}" in msg
    assert f"doesn't match record board={METRO_BOARD} mac={METRO_MAC}" in msg
    assert "(check msc_filter" in msg and "usb-0:1.2:" in msg
    # Only the MAC on record: a different MAC still fails.
    ctx.device = {"id": "metro", "mac_address": METRO_MAC}
    with pytest.raises(StageError, match="doesn't match record mac="):
        _checkin_expectation(ctx, {})
    # A record MAC in the reversed (WiFiNINA) byte order is the same board.
    ctx.dut_board_id, ctx.dut_mac = METRO_BOARD, METRO_MAC
    ctx.device = {"id": "metro", "mac": ":".join(reversed(METRO_MAC.split(":")))}
    assert _checkin_expectation(ctx, {}).mac == METRO_MAC
    # Nothing on record: the boot_out is used as before.
    ctx.device = {"id": "metro"}
    assert _checkin_expectation(ctx, {}) == METRO


async def test_verify_checkin_fails_on_a_boot_out_from_another_board(broker, monkeypatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    async def _files(*_a: Any, **_k: Any) -> dict[str, str]:  # the wrong board's drive
        return {"/mnt/wipper_boot_out.txt": METRO_BOOT_OUT}

    monkeypatch.setattr(bs, "read_msc_files", _files)
    broker([_Msg(f"hils2r/ws-d2b/{METRO_UID}")])
    lines: list[str] = []
    ctx = _ctx(
        lines, msc_filter="usb-0:1.2:",
        device={"id": "revtft", "ws_board_id": REVTFT_BOARD, "mac": REVTFT_MAC},
    )
    with pytest.raises(StageError, match="boot_out identity .* doesn't match record"):
        await run_stages(
            [{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 0.3}], ctx
        )
    assert ctx.protomq_uid == ""


async def test_print_boot_log_records_the_dut_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    async def _files(*_a: Any, **_k: Any) -> dict[str, str]:
        # A stale CircuitPython boot_out.txt on the same volume must not win.
        return {
            "/mnt/wipper_boot_out.txt": METRO_BOOT_OUT,
            "/mnt/boot_out.txt": "Adafruit CircuitPython 9.2.1\nBoard ID:adafruit_metro_esp32s2\n",
        }

    monkeypatch.setattr(bs, "read_msc_files", _files)
    lines: list[str] = []
    ctx = _ctx(lines, msc_filter="usb-0:1.1.3:")
    await run_stages([{"type": "print_boot_log"}], ctx)
    assert (ctx.dut_board_id, ctx.dut_mac) == (METRO_BOARD, METRO_MAC)


async def test_verify_checkin_reads_the_boot_out_itself(broker, monkeypatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    async def _files(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"/mnt/wipper_boot_out.txt": METRO_BOOT_OUT}

    monkeypatch.setattr(bs, "read_msc_files", _files)
    broker([_Msg(f"hils2r/ws-d2b/{REVTFT_UID}")])
    lines: list[str] = []
    ctx = _ctx(lines, msc_filter="usb-0:1.1.3:")
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages(
            [{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 0.3}], ctx
        )
    assert ctx.dut_board_id == METRO_BOARD


# --------------------------------------------------------------------------- #
# Fresh check-in after a reset (review M1)                                     #
# --------------------------------------------------------------------------- #
# protoMQ's state/clients list has no connect time, and the broker keeps a dead
# client listed until its keepalive expires. After the DUT is reset on a broker
# it was already connected to, the listed session may be the old one: it must
# not pass verify_checkin while the board is still rebooting.
async def test_v2_fresh_only_ignores_a_listed_session(broker) -> None:
    broker([_clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}"))])
    stale: list[str] = []
    inj = WsI2cProbeInjector(
        broker_host="b", io_username="hils2r", expect=METRO, fresh_only=True,
        on_stale=stale.append,
    )
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None
    assert stale == [METRO_UID]


async def test_v2_fresh_only_takes_new_traffic_and_skips_retained(broker) -> None:
    broker([
        _clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}")),
        _Msg(f"hils2r/ws-d2b/{METRO_UID}", retain=True),  # held by the broker, not new
    ])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r", expect=METRO, fresh_only=True)
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None

    broker([
        _clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}")),
        _Msg(f"hils2r/ws-d2b/{METRO_UID}", payload=I2C_EVENT),  # other D2B: not one
        _Msg(f"hils2r/ws-d2b/{METRO_UID}", payload=CHECKIN),  # the rebooted DUT's check-in
    ])
    inj = WsI2cProbeInjector(broker_host="b", io_username="hils2r", expect=METRO, fresh_only=True)
    assert await inj.wait_for_checkin(timeout=2, settle_s=0) == METRO_UID


async def test_v1_fresh_only_never_falls_back_to_a_listed_session(broker) -> None:
    broker([_clients((f"io-wipper-{METRO_UID}", f"hils2r/wprsnpr/io-wipper-{METRO_UID}/x/#"))])
    stale: list[str] = []
    inj = WsSignalInjector(
        broker_host="b", io_username="hils2r", expect=METRO, fresh_only=True,
        on_stale=stale.append,
    )
    assert await inj.wait_for_checkin(timeout=0.3, settle_s=0) is None
    assert stale == [f"io-wipper-{METRO_UID}"]


def _broker_ctx(lines: list[str]) -> BenchContext:
    """A ctx whose broker is launched by a ``launch_protomq`` stage."""

    async def _launch() -> tuple[str, int]:
        return "127.0.0.1", 1884

    ctx = _ctx(lines, dut_board_id=METRO_BOARD, dut_mac=METRO_MAC, launch_protomq=_launch)
    ctx.protomq_host, ctx.protomq_port = "", 0
    return ctx


@pytest.fixture
def no_op_power_cycle(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import hil_controller.adapters.bench_stages as bs

    calls: list[str] = []

    async def _cycle(stage: dict[str, Any], ctx: BenchContext) -> None:
        calls.append("power_cycle")

    monkeypatch.setitem(bs.STAGE_HANDLERS, "power_cycle", _cycle)
    return calls


async def test_verify_checkin_after_a_reset_needs_a_fresh_checkin(
    broker, no_op_power_cycle
) -> None:
    # Broker up, DUT already on it, then a power_cycle: the DUT is still listed
    # (dead session) but publishes nothing new. That is not a check-in.
    broker([_clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}"))])
    lines: list[str] = []
    ctx = _broker_ctx(lines)
    stages = [
        {"type": "launch_protomq"},
        {"type": "power_cycle"},
        {"type": "verify_checkin", "proto": "auto", "checkin_timeout_s": 0.3},
    ]
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages(stages, ctx)
    assert no_op_power_cycle == ["power_cycle"]
    assert ctx.last_reset_at > 0 and ctx.reset_since_broker
    assert any("fresh check-in only" in ln for ln in lines)
    assert any("may predate the DUT's last reset" in ln and METRO_UID in ln for ln in lines)
    assert ctx.protomq_uid == ""

    # The rebooted DUT checks in again while the watcher listens: that counts.
    broker([
        _clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}")),
        _Msg(f"hils2r/ws-d2b/{METRO_UID}", payload=CHECKIN),
    ])
    lines.clear()
    await run_stages([{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 2}], ctx)
    assert any(f"CHECKIN_VERDICT ok=true uid={METRO_UID}" in ln for ln in lines)


async def test_listed_session_counts_when_no_reset_followed_the_broker(
    broker, no_op_power_cycle
) -> None:
    # A reset BEFORE the broker started cannot leave a session on it, so the
    # state/clients pickup (a DUT that checked in before the watcher) stays.
    broker([_clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}"))])
    lines: list[str] = []
    ctx = _broker_ctx(lines)
    stages = [
        {"type": "power_cycle"},
        {"type": "launch_protomq"},
        {"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 2},
    ]
    await run_stages(stages, ctx)
    assert ctx.protomq_uid == METRO_UID

    # With no reset in the job at all, likewise.
    lines.clear()
    ctx = _broker_ctx(lines)
    await run_stages(
        [{"type": "launch_protomq"}, {"type": "verify_checkin", "proto": "v2"}], ctx
    )
    assert ctx.protomq_uid == METRO_UID


async def test_fresh_checkin_stage_override(broker, no_op_power_cycle) -> None:
    broker([_clients((METRO_UID, f"hils2r/ws-b2d/{METRO_UID}"))])
    lines: list[str] = []
    ctx = _broker_ctx(lines)
    # fresh_checkin: false lets a caller who knows the session is new accept it.
    await run_stages([
        {"type": "launch_protomq"},
        {"type": "power_cycle"},
        {"type": "verify_checkin", "proto": "v2", "fresh_checkin": "false"},
    ], ctx)
    assert ctx.protomq_uid == METRO_UID
    # fresh_checkin: true forces it with no reset recorded.
    ctx = _broker_ctx(lines)
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages([
            {"type": "launch_protomq"},
            {"type": "verify_checkin", "proto": "v2", "fresh_checkin": True,
             "checkin_timeout_s": 0.3},
        ], ctx)


def test_reset_stage_classification() -> None:
    from hil_controller.adapters.bench_stages import _stage_resets_dut

    for stype in ("power_cycle", "flash", "erase", "enter_bootloader", "enter_bootsel",
                  "picotool_rescue", "esptool_rescue", "bossac_rescue", "bridge_rescue"):
        assert _stage_resets_dut({"type": stype}), stype
    for stype in ("verify_checkin", "launch_protomq", "print_boot_log", "capture_display"):
        assert not _stage_resets_dut({"type": stype}), stype
    assert _stage_resets_dut({"type": "serial_probe", "pokes": ["enter", "ctrl_d"]})
    assert not _stage_resets_dut({"type": "serial_probe", "pokes": ["enter"]})
