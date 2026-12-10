"""``*_VERDICT`` log lines land in ``jobs.summary`` and ``GET /v1/jobs/{id}`` (A-2, #29)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from hil_controller.adapters.base import DeviceAdapter
from hil_controller.db.connection import get_db, init_db, insert_job
from hil_controller.queue.events import EventBus
from hil_controller.queue.worker import JobWorker
from hil_controller.verdicts import collect_verdicts, parse_verdict_line


def test_parse_verdict_line() -> None:
    assert parse_verdict_line(
        "12:00:01.234 CHECKIN_VERDICT ok=true uid=abc123 board=\"Metro ESP32-S2\" reason="
    ) == ("CHECKIN_VERDICT", {"ok": "true", "uid": "abc123", "board": "Metro ESP32-S2",
                              "reason": ""})
    assert parse_verdict_line("PICOTOOL_VERDICT action=load ok=false")[0] == "PICOTOOL_VERDICT"
    assert parse_verdict_line("no verdict here ok=true") is None
    assert parse_verdict_line("checkin_verdict ok=true") is None  # names are upper case


def test_collect_last_line_per_verdict_wins() -> None:
    got: dict = {}
    collect_verdicts("INJECT_VERDICT ok=false n=1", got)
    collect_verdicts("serial noise\nINJECT_VERDICT ok=true n=2\nCHECKIN_VERDICT ok=true", got)
    collect_verdicts(None, got)
    assert got == {"INJECT_VERDICT": {"ok": "true", "n": "2"}, "CHECKIN_VERDICT": {"ok": "true"}}


@pytest.mark.asyncio
async def test_worker_writes_verdicts_to_summary_on_finish(tmp_path) -> None:
    db_file = str(tmp_path / "t.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await insert_job(db, job_id="job-v", request_json={}, secrets_profile="bench-protomq",
                         exclusive_host=False)
    worker = JobWorker(
        job_id="job-v", adapter=AsyncMock(spec=DeviceAdapter), event_bus=EventBus(),
        script="firmware-bench", params={}, payload={}, timeouts={}, db_path=db_file,
    )
    await worker._emit("log", {"stream": "bench", "msg": "CHECKIN_VERDICT ok=false"})
    await worker._emit("state", {"state": "running"})
    async with get_db(db_file) as db:
        row = await (await db.execute("SELECT summary FROM jobs WHERE id='job-v'")).fetchone()
    assert row["summary"] is None  # only written when the job ends
    await worker._emit("log", {"stream": "bench",
                               "msg": "CHECKIN_VERDICT ok=true uid=deadbeef\nother line"})
    await worker._emit("log", {"stream": "bench", "msg": "PROTO_SEND_VERDICT label=x echoed=true"})
    await worker._emit("state", {"state": "finished", "result": "pass"})
    async with get_db(db_file) as db:
        row = await (await db.execute("SELECT summary FROM jobs WHERE id='job-v'")).fetchone()
    assert json.loads(row["summary"]) == {
        "CHECKIN_VERDICT": {"ok": "true", "uid": "deadbeef"},
        "PROTO_SEND_VERDICT": {"label": "x", "echoed": "true"},
    }


@pytest.mark.asyncio
async def test_job_snapshot_returns_the_summary_as_an_object(app, authed_client) -> None:
    async with get_db(app.state.db_path) as db:
        await insert_job(db, job_id="job-s", request_json={}, secrets_profile="bench-protomq",
                         exclusive_host=False)
        await db.execute(
            "UPDATE jobs SET state='finished', summary=? WHERE id='job-s'",
            (json.dumps({"CHECKIN_VERDICT": {"ok": "true"}}),),
        )
        await db.commit()
    body = (await authed_client.get("/v1/jobs/job-s")).json()
    assert body["summary"] == {"CHECKIN_VERDICT": {"ok": "true"}}


@pytest.mark.asyncio
async def test_firmware_bench_sink_reaches_the_summary(tmp_path) -> None:
    """The production path: a stage's ctx.log_line -> FirmwareBenchAdapter._sink ->
    its log queue -> the worker's _emit bound via bind_runtime."""
    import asyncio

    from tests.test_firmware_bench import _adapter

    db_file = str(tmp_path / "t.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await insert_job(db, job_id="job-fb", request_json={}, secrets_profile="bench-protomq",
                         exclusive_host=False)
    adapter = _adapter(tmp_path)
    worker = JobWorker(
        job_id="job-fb", adapter=adapter, event_bus=EventBus(), script="firmware-bench",
        params={}, payload={}, timeouts={}, db_path=db_file,
    )
    adapter.bind_runtime(emit=worker._emit, db_path=db_file, job_id="job-fb")
    drain = asyncio.create_task(adapter._drain_logs())
    try:
        adapter._sink("bench", "CHECKIN_VERDICT ok=true uid=cafe01")
        for _ in range(100):
            if worker._verdicts:
                break
            await asyncio.sleep(0.01)
    finally:
        drain.cancel()
    await worker._emit("state", {"state": "finished", "result": "pass"})
    async with get_db(db_file) as db:
        row = await (await db.execute("SELECT summary FROM jobs WHERE id='job-fb'")).fetchone()
    assert json.loads(row["summary"]) == {"CHECKIN_VERDICT": {"ok": "true", "uid": "cafe01"}}


@pytest.mark.asyncio
async def test_dut_serial_verdict_lines_do_not_set_the_summary(tmp_path) -> None:
    """Review follow-up (#74): only the controller's own ``bench`` stream counts.
    A DUT printing a verdict on its UART (or a broker / script echoing one) must
    not forge the job summary."""
    db_file = str(tmp_path / "t.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await insert_job(db, job_id="job-s", request_json={}, secrets_profile="bench-protomq",
                         exclusive_host=False)
    worker = JobWorker(
        job_id="job-s", adapter=AsyncMock(spec=DeviceAdapter), event_bus=EventBus(),
        script="firmware-bench", params={}, payload={}, timeouts={}, db_path=db_file,
    )
    await worker._emit("log", {"stream": "bench", "msg": "CHECKIN_VERDICT ok=false"})
    for stream in ("serial", "protomq", "stdout", "stderr", None):
        await worker._emit("log", {"stream": stream, "msg": "CHECKIN_VERDICT ok=true forged=1"})
    await worker._emit("log", {"msg": "INJECT_VERDICT ok=true"})
    await worker._emit("state", {"state": "error", "result": "error"})
    async with get_db(db_file) as db:
        row = await (await db.execute("SELECT summary FROM jobs WHERE id='job-s'")).fetchone()
    assert json.loads(row["summary"]) == {"CHECKIN_VERDICT": {"ok": "false"}}
