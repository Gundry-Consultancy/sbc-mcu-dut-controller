"""Inject stages publish under the IO username the DUT really uses.

Smoke 2026-12-09 (issue 4 in the smoke results): with placeholder secrets the
local-broker path rewrites IO_USERNAME to a job-derived user, but
``inject_protobuf`` still defaulted its topic user to ``"hil"``, so injects went
to ``hil/ws-b2d/<uid>`` while the DUT listened on ``<derived>/ws-b2d/<uid>``.
The workaround was a real-looking IO_USERNAME plus ``io_username`` on every
inject; neither is needed now.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters.bench_stages import BenchContext, _job_io_user, run_stages
from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter
from hil_controller.adapters.flashers.base import Artifact

JOB_ID = "13554091-4edd-4e4c-becc-8d85dff7869b"
DERIVED = FirmwareBenchAdapter.anon_io_cred(JOB_ID)


@pytest.fixture
def injectors(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Fake v2 injector that remembers the io_username it was built with."""
    import hil_controller.adapters.ws_i2c_inject as module

    made: list[dict[str, Any]] = []

    def factory(**kw: Any) -> AsyncMock:
        made.append(kw)
        user = kw.get("io_username")
        inj = AsyncMock()
        inj.b2d_topic = MagicMock(side_effect=lambda uid: f"{user}/ws-b2d/{uid}")
        inj._echo.return_value = {"status": "OK"}
        inj.wait_for_checkin.return_value = "feather-uid"
        return inj

    monkeypatch.setattr(module, "WsI2cProbeInjector", factory)
    return made


def _ctx(lines: list[str], secrets: dict[str, str], **kw: Any) -> BenchContext:
    transport = AsyncMock()
    return BenchContext(
        dut_transport=transport,
        hub_transport=transport,
        flash_serial_port="/dev/ttyACM0",
        artifact=Artifact(path="/tmp/fw.bin", kind="combined_bin", offset=0),
        emit=lines.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        secrets=secrets,
        **kw,
    )


def _derived_secrets() -> dict[str, str]:
    """What firmware-bench writes for placeholder creds on the local broker."""
    adapter = FirmwareBenchAdapter(
        controller_transport=AsyncMock(),
        dut_transport=AsyncMock(),
        hub_transport=AsyncMock(),
        job_id=JOB_ID,
        device={"id": "revtft"},
        params={},
        # controller.env-style placeholders: the local broker gets a derived user
        secrets={"IO_USERNAME": "hil", "IO_KEY": "placeholder", "WIFI_SSID": "s",
                 "WIFI_PASSWORD": "p"},
    )
    adapter._sink = lambda *_a: None  # type: ignore[method-assign]
    adapter._maybe_derive_anon_io_creds()
    return adapter.secrets


async def test_inject_defaults_to_the_job_derived_username(injectors) -> None:
    secrets = _derived_secrets()
    assert secrets["IO_USERNAME"] == DERIVED != "hil"
    lines: list[str] = []
    await run_stages(
        [{"type": "inject_protobuf", "payload_hex": "aa"}],
        _ctx(lines, secrets, protomq_uid="feather-uid"),
    )
    assert injectors[-1]["io_username"] == DERIVED
    # The derived user doubles as the derived IO_KEY, so logs mask it to its last 4.
    assert any(f"topic=****{DERIVED[-4:]}/ws-b2d/feather-uid" in ln for ln in lines), lines


async def test_explicit_io_username_still_wins(injectors) -> None:
    lines: list[str] = []
    await run_stages(
        [{"type": "inject_protobuf", "payload_hex": "aa", "io_username": "someone"}],
        _ctx(lines, _derived_secrets(), protomq_uid="feather-uid"),
    )
    assert injectors[-1]["io_username"] == "someone"


async def test_verify_checkin_records_the_user_and_injects_follow_it(injectors) -> None:
    lines: list[str] = []
    ctx = _ctx(lines, {"IO_USERNAME": "realuser", "IO_KEY": "k"})
    await run_stages([{"type": "verify_checkin", "proto": "v2"}], ctx)
    assert ctx.protomq_io_user == "realuser"
    assert ctx.protomq_uid == "feather-uid"
    ctx.secrets["IO_USERNAME"] = "changed-later"  # the observed user wins over secrets
    await run_stages([{"type": "inject_protobuf", "payload_hex": "aa"}], ctx)
    assert injectors[-1]["io_username"] == "realuser"


def test_job_io_user_resolution_order() -> None:
    ctx = _ctx([], {})
    assert _job_io_user(ctx) == "hil"  # nothing known: the old default
    ctx.secrets["IO_USERNAME"] = DERIVED
    assert _job_io_user(ctx) == DERIVED
    ctx.protomq_io_user = "seen"
    assert _job_io_user(ctx) == "seen"
    assert _job_io_user(ctx, {"io_username": "explicit"}) == "explicit"
    assert _job_io_user(ctx, {"io_username": ""}) == "seen"
