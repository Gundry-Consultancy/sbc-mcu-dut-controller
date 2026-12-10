"""Broker-side check-in recorder: every WipperSnapper check-in from job start.

Why (matrix 2026-12-09 infra 4): ``verify_checkin`` subscribes when its stage
starts. After a reset it only accepts traffic it sees live (protoMQ's
``state/clients`` list has no connect time), so a fast board that checked in
while an earlier stage was still running (``print_boot_log`` retrying ~26 s on
a board with no USB drive, the Metro right after a watchdog-reset flash) was
listed but never accepted, and the stage timed out with the board connected.

The recorder subscribes to ``+/ws-d2b/#`` and ``+/wprsnpr/#`` as soon as the
job's broker is up and keeps each non-retained message's topic with its
receive time (``time.monotonic()``) and, for a v2 message, whether it is a
check-in ``request`` (decoded once, at record time). ``verify_checkin`` then
accepts a check-in recorded after the DUT's last reset took effect as fresh.
Only a v2 check-in request counts (review F2 of PR #57): the old session's
other D2B traffic can still arrive after a reset stage starts. Topics are
interpreted with the live watchers' own helpers, so both agree on what a
check-in is.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

try:
    import aiomqtt

    _AIOMQTT_AVAILABLE = True
except ImportError:  # pragma: no cover - aiomqtt is a runtime dependency
    _AIOMQTT_AVAILABLE = False

#: Subscriptions: every user's v2 device-to-broker and v1 topics.
RECORD_TOPICS = ("+/ws-d2b/#", "+/wprsnpr/#")
#: Messages kept (oldest dropped first).
MAX_RECORDS = 5000


@dataclass(frozen=True)
class RecordedCheckin:
    """One check-in seen on the job's broker."""

    at: float  # time.monotonic() when received
    uid: str
    proto: str  # "v1" | "v2"
    topic: str


def checkin_from_topic(topic: str, io_username: str) -> tuple[str, str] | None:
    """``(uid, proto)`` when *topic* is a check-in of *io_username*'s device.

    The live watchers' topic rules: v2 = a message on ``<user>/ws-d2b/<uid>``
    (``WsI2cProbeInjector._checkin_uid``); v1 = ``pinConfigComplete`` on
    ``<user>/wprsnpr/<uid>/...`` (``WsSignalInjector`` "ready"). For v2 the
    payload must also be a check-in request (:meth:`CheckinRecorder.checkins_since`).
    """
    from hil_controller.adapters.ws_i2c_inject import WsI2cProbeInjector
    from hil_controller.adapters.ws_signal_inject import _TOPIC_PINCFG_DONE, WsSignalInjector

    v2 = WsI2cProbeInjector(broker_host="", io_username=io_username)._checkin_uid(topic)
    if v2:
        return v2, "v2"
    v1 = WsSignalInjector(broker_host="", io_username=io_username)._uid_from_topic(topic)
    if v1 and topic.endswith(_TOPIC_PINCFG_DONE):
        return v1, "v1"
    return None


class CheckinRecorder:
    """Records check-in topics on one broker for the rest of the job."""

    def __init__(self, broker_host: str, mqtt_port: int) -> None:
        self.broker_host = broker_host
        self.mqtt_port = mqtt_port
        #: ``(receive time, topic, is a v2 check-in request)``.
        self.messages: list[tuple[float, str, bool]] = []
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()

    def record(
        self,
        topic: str,
        *,
        retained: bool = False,
        at: float | None = None,
        payload: Any = None,
    ) -> None:
        """Keep one message (retained ones never count: they predate the job)."""
        if retained:
            return
        from hil_controller.adapters.ws_i2c_inject import is_v2_checkin_request

        request = "/ws-d2b/" in topic and is_v2_checkin_request(payload)
        self.messages.append((time.monotonic() if at is None else at, topic, request))
        if len(self.messages) > MAX_RECORDS:
            del self.messages[: len(self.messages) - MAX_RECORDS]

    async def start(self, *, ready_timeout_s: float = 5.0) -> bool:
        """Subscribe in the background; True once the subscriptions are confirmed."""
        if not _AIOMQTT_AVAILABLE:
            return False
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=ready_timeout_s)
        except TimeoutError:
            return False
        return True

    async def _run(self) -> None:
        try:
            async with aiomqtt.Client(hostname=self.broker_host, port=self.mqtt_port) as client:
                for topic in RECORD_TOPICS:
                    await client.subscribe(topic)
                self._ready.set()
                async for message in client.messages:
                    self.record(
                        str(message.topic),
                        retained=bool(getattr(message, "retain", 0)),
                        payload=message.payload,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the live watchers still work without it
            log.warning("check-in recorder stopped: %s", exc)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None

    def checkins_since(self, since: float, io_username: str) -> list[RecordedCheckin]:
        """Check-ins of *io_username*'s devices received at or after *since*.

        v2: only a check-in ``request`` payload; v1: ``pinConfigComplete``.
        """
        out: list[RecordedCheckin] = []
        for at, topic, request in list(self.messages):
            if at < since:
                continue
            hit = checkin_from_topic(topic, io_username)
            if hit and hit[1] == "v2" and not request:
                continue
            if hit:
                out.append(RecordedCheckin(at=at, uid=hit[0], proto=hit[1], topic=topic))
        return out


def recorder_note(rec: RecordedCheckin, since: float) -> str:
    return f"{rec.uid} ({rec.proto}) checked in {rec.at - since:.1f}s after the last reset"


__all__: list[Any] = [
    "CheckinRecorder",
    "RecordedCheckin",
    "checkin_from_topic",
    "recorder_note",
]
