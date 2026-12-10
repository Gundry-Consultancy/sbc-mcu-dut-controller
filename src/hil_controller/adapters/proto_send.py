"""Generic protobuf sender plumbing: topic routing, echo capture, echo summary.

``inject_protobuf`` encodes a message with the job's own protoMQ (see
``protomq_launcher.SEND_JSON_JS``), publishes it with protoMQ ``POST /api/echo``
and, when ``echo`` is on, proves what went over the wire:

1. subscribe to the device's topics and let the subscription settle (a fast
   reply at QoS 0 is otherwise lost, as the I2C probe path learned);
2. publish;
3. collect every frame on those topics for ``timeout_s``: the broker's own
   delivery of the message just sent (the *echo*) and whatever the device
   publishes back (D2B);
4. decode all frames in one ``node`` call with the job's ``decodeByTopic``, so
   the logged JSON is the broker's decoded view of the bytes.

Topics:

- v2: ``<user>/ws-b2d/<uid>`` (sent) and ``<user>/ws-d2b/<uid>`` (replies).
- v1: ``<user>/wprsnpr/<uid>/signals/broker[/<sub>]`` (sent) and the device's
  ``.../signals/device[/<sub>]`` replies, captured with ``<user>/wprsnpr/<uid>/#``.

A v2 display Add / Write gets **no** D2B acknowledgement (``DeviceToBroker``
has no display arm); only a ``ws.error`` frame comes back on failure. So "no
reply" is the normal v2 display success case and ``expect_reply`` is opt-in. v1
replies with a ``DisplayResponse`` / ``I2CResponse``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

try:
    import aiomqtt

    _AIOMQTT_AVAILABLE = True
except ImportError:  # pragma: no cover - aiomqtt is a hard dependency
    _AIOMQTT_AVAILABLE = False

#: protoMQ ``protobufs.js`` ``V1_SIGNAL_SUBTOPICS`` (b2d side): broker subtopic ->
#: request message under ``wippersnapper.signal.v1``. Mirrored by the node
#: sender; ``tests/test_proto_send.py`` checks parity with the vendored protoMQ.
V1_B2D_SUBTOPICS: dict[str, str] = {
    "": "CreateSignalRequest",
    "i2c": "I2CRequest",
    "ds18x20": "Ds18x20Request",
    "servo": "ServoRequest",
    "pwm": "PWMRequest",
    "pixel": "PixelsRequest",
    "uart": "UARTRequest",
    "display": "DisplayRequest",
}

#: Most frames one capture keeps (and decodes).
MAX_FRAMES = 64

#: JSON keys the node sender refuses outright (they name JavaScript object
#: internals, never a protobuf field). Checked here too so a bad payload fails
#: at submit, before any node process or hardware is involved.
RESERVED_JSON_KEYS = frozenset({"__proto__", "constructor", "prototype"})


def reserved_key_path(obj: Any, path: str = "payload_json") -> str | None:
    """Path of the first :data:`RESERVED_JSON_KEYS` key anywhere in *obj*, else None."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            here = f"{path}.{key}"
            if key in RESERVED_JSON_KEYS:
                return here
            found = reserved_key_path(value, here)
            if found:
                return found
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found = reserved_key_path(value, f"{path}[{i}]")
            if found:
                return found
    return None


class EchoError(RuntimeError):
    """The echo capture could not run (no MQTT client, broker unreachable)."""


def message_api(message_type: str) -> str:
    """``v1`` for ``wippersnapper.*`` types, else ``v2`` (``ws.*``)."""
    return "v1" if message_type.lstrip(".").startswith("wippersnapper.") else "v2"


def v2_topics(io_user: str, uid: str) -> tuple[str, str]:
    """``(b2d, d2b)`` topics of a v2 device."""
    return f"{io_user}/ws-b2d/{uid}", f"{io_user}/ws-d2b/{uid}"


def v1_topic(io_user: str, uid: str, suffix: str) -> str:
    """A v1 broker->device topic, e.g. suffix ``signals/broker/display``."""
    return f"{io_user}/wprsnpr/{uid}/{suffix.strip('/')}"


def watch_topics(api: str, io_user: str, uid: str) -> list[str]:
    """Topics an echo capture subscribes to for one device."""
    if api == "v1":
        return [f"{io_user}/wprsnpr/{uid}/#"]
    return list(v2_topics(io_user, uid))


def is_reply(topic: str) -> bool:
    """True for a device->broker frame (v2 ``ws-d2b``, v1 ``signals/device`` etc.)."""
    if "/ws-d2b/" in topic:
        return True
    return "/wprsnpr/" in topic and (
        "/signals/device" in topic or topic.endswith("/info/status/device/complete")
    )


async def publish_with_capture(
    *,
    broker_host: str,
    mqtt_port: int,
    topics: list[str],
    publish: Callable[[], Awaitable[Any]],
    timeout_s: float = 5.0,
    settle_s: float = 0.5,
    stats: dict[str, Any] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Subscribe to *topics*, settle, ``await publish()``, collect frames.

    Returns ``(publish_result, frames)``; each frame is
    ``{"topic", "hex", "t_s"}`` (seconds after the send started).

    Frames are read by a task that runs from the subscription on, so each is
    stamped as it arrives. Anything that arrives **before** the send (other
    D2B traffic, a late ``ws.error`` from an earlier stage) is dropped, not
    counted as a reply to this message; *stats* (if given) gets
    ``ignored_before_send``. A reply that arrives after ``timeout_s`` is
    missed, so give slow operations (an EPD Add) a longer window.
    """
    if not _AIOMQTT_AVAILABLE:
        raise EchoError("aiomqtt not installed; cannot capture the echo")
    loop = asyncio.get_running_loop()
    frames: list[dict[str, Any]] = []
    result: Any = None
    published = False
    sent_at: float | None = None
    ignored = 0

    async def collect(client: Any) -> None:
        nonlocal ignored
        async for message in client.messages:
            arrived = loop.time()
            if sent_at is None:
                ignored += 1
                continue
            data = message.payload
            if isinstance(data, str):
                data = data.encode("latin1")
            if not isinstance(data, (bytes, bytearray)):
                continue
            frames.append(
                {
                    "topic": str(message.topic),
                    "hex": bytes(data).hex(),
                    "t_s": round(arrived - sent_at, 3),
                }
            )
            if len(frames) >= MAX_FRAMES:
                return

    try:
        async with aiomqtt.Client(hostname=broker_host, port=mqtt_port) as client:
            for topic in topics:
                await client.subscribe(topic)
            reader = asyncio.create_task(collect(client))
            try:
                # Let the reader drain anything already queued, then settle.
                await asyncio.sleep(0)
                if settle_s > 0:
                    await asyncio.sleep(settle_s)
                if reader.done():
                    reader.result()  # the subscription dropped: raise it here
                sent_at = loop.time()
                result = await publish()  # HTTP errors propagate unchanged
                published = True
                remaining = sent_at + timeout_s - loop.time()
                if remaining > 0:
                    await asyncio.wait({reader}, timeout=remaining)
                if reader.done():
                    reader.result()
            finally:
                if not reader.done():
                    reader.cancel()
                    try:
                        await reader
                    except asyncio.CancelledError:
                        pass
    except (aiomqtt.MqttError, OSError) as exc:
        if published:
            # Sent, but the subscriber dropped: keep what was captured.
            log.warning("echo capture ended early: %s", exc)
            return result, frames
        raise EchoError(f"echo capture could not subscribe on the broker: {exc}") from exc
    finally:
        if stats is not None:
            stats["ignored_before_send"] = ignored
    return result, frames


#: v1 ``DisplayResponse`` arms and the bool that says the request worked. A
#: proto3 ``false`` is not on the wire and protobufjs ``toObject`` (no
#: ``defaults``) leaves it out, so "absent" is a failure too.
_V1_DISPLAY_OK = {"displayAdded": "didAdd", "displayRemoved": "didRemove"}
#: v1 ``I2CResponse`` arms carrying a ``BusResponse``. ``BUS_RESPONSE_UNSPECIFIED``
#: (0, so absent after decoding) is "unspecified error" in the proto.
_V1_I2C_BUS_ARMS = (
    "respI2cInit", "respI2cScan", "respI2cDeviceInit", "respI2cDeviceDeinit",
    "respI2cDeviceUpdate",
)
_V1_BUS_OK = "BUS_RESPONSE_SUCCESS"


def reply_error(body: Any) -> str | None:
    """Why a decoded device reply reports a failure, else None.

    v2: a ``ws.error`` arm (``{"error": ...}``). v1: a ``DisplayResponse`` whose
    ``displayAdded.didAdd`` / ``displayRemoved.didRemove`` is not true, or an
    ``I2CResponse`` whose ``busResponse`` is not ``BUS_RESPONSE_SUCCESS``
    (``BUS_RESPONSE_DEVICE_INIT_FAIL``, ``BUS_RESPONSE_UNSUPPORTED_SENSOR`` ...).
    """
    if not isinstance(body, dict):
        return None
    if "error" in body:
        return "ws.error"
    for arm, flag in _V1_DISPLAY_OK.items():
        sub = body.get(arm)
        if isinstance(sub, dict) and sub.get(flag) is not True:
            return f"{arm}.{flag}=false"
    for arm in _V1_I2C_BUS_ARMS:
        sub = body.get(arm)
        if isinstance(sub, dict):
            bus = sub.get("busResponse", "BUS_RESPONSE_UNSPECIFIED")
            if bus != _V1_BUS_OK:
                return f"{arm}.busResponse={bus}"
    return None


def summarize_echo(
    *,
    sent_topic: str,
    sent_hex: str,
    decoded: list[dict[str, Any]],
) -> dict[str, Any]:
    """Split decoded frames into the echo of the sent message, other broker
    traffic, device replies and device errors.

    ``decoded`` entries are ``{topic, hex?, decoded, name?, json?, t_s?}``
    (protomq ``decodeByTopic`` output merged with the raw frame). A reply is an
    error when :func:`reply_error` says so (v2 ``ws.error``, v1 failed
    ``DisplayResponse`` / ``I2CResponse``); its frame gets ``"error_reason"``.
    """
    echo: dict[str, Any] | None = None
    broker_other: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for frame in decoded:
        topic = frame.get("topic", "")
        if is_reply(topic):
            replies.append(frame)
            why = reply_error(frame.get("json"))
            if why:
                errors.append({**frame, "error_reason": why})
        elif echo is None and topic == sent_topic and frame.get("hex") == sent_hex:
            echo = frame
        else:
            broker_other.append(frame)
    return {
        "echoed": echo is not None,
        "echo": echo,
        "replies": replies,
        "errors": errors,
        "broker_other": broker_other,
    }


_TYPE_NAME = re.compile(r"\.?[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+")
_DISPLAY_ACTIONS = ("add", "write", "modify", "remove")


def build_send_stage(
    *,
    message_type: str | None = None,
    payload: dict[str, Any] | None = None,
    display_action: str | None = None,
    display: dict[str, Any] | None = None,
    proto: str | None = None,
    api: str | None = None,
    protobuf_ref: str | None = None,
    echo: bool | dict[str, Any] = False,
    settle_s: float = 0.0,
    label: str | None = None,
) -> dict[str, Any]:
    """Build (and pre-validate) an ``inject_protobuf`` stage for a job's ``params.stages``.

    Either a generic send (``message_type`` + ``payload``) or a display builder
    (``display_action`` + ``display`` params). Returns ``{"stage", "params",
    "preview"}``: ``params`` holds the ``protobuf_ref`` pin the job needs.
    Field-level validation against the real protos happens in the job, where
    the broker's own protoMQ encodes the message; display parameters are
    checked here already. Raises ``ValueError`` naming the problem.
    """
    from hil_controller.adapters.ws_display_json import (
        LAYOUT_PROTOBUF_REF,
        build_display_message,
    )

    generic = message_type is not None or payload is not None
    if generic == (display_action is not None):
        raise ValueError(
            "give either message_type + payload (generic send) or display_action + display"
        )
    stage: dict[str, Any] = {"type": "inject_protobuf"}
    params: dict[str, Any] = {}
    preview: dict[str, Any] = {}
    if generic:
        if proto or api:
            raise ValueError(
                "proto / api select a display builder layout; a generic send takes its "
                "API from message_type (ws.* = v2, wippersnapper.* = v1) and its protos "
                "from protobuf_ref"
            )
        if not message_type or not _TYPE_NAME.fullmatch(message_type):
            raise ValueError(
                "message_type must be a fully-qualified protobuf message name, e.g. "
                "ws.display.B2D or wippersnapper.signal.v1.DisplayRequest"
            )
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object for message_type")
        bad = reserved_key_path(payload, "payload")
        if bad:
            raise ValueError(f"{bad}: reserved key, not a protobuf field")
        stage.update(message_type=message_type, payload_json=payload)
        preview = {"api": message_api(message_type)}
    else:
        if display_action not in _DISPLAY_ACTIONS:
            raise ValueError(f"display_action must be one of {', '.join(_DISPLAY_ACTIONS)}")
        if not isinstance(display, dict):
            raise ValueError("display must be an object of builder parameters")
        mtype, body, layout = build_display_message(
            display_action, display, proto=proto, api=api
        )
        stage_params = dict(display)
        if proto:
            stage_params["proto"] = proto
        elif api:
            stage_params["api"] = api
        stage.update(kind=f"display_{display_action}", params=stage_params)
        preview = {"api": message_api(mtype), "layout": layout,
                   "message_type": mtype, "payload_json": body}
        if not protobuf_ref and layout in LAYOUT_PROTOBUF_REF:
            protobuf_ref = LAYOUT_PROTOBUF_REF[layout]
    if protobuf_ref:
        params["protobuf_ref"] = protobuf_ref
    if echo:
        stage["echo"] = echo
    if settle_s:
        stage["settle_s"] = settle_s
    if label:
        stage["label"] = label
    return {"stage": stage, "params": params, "preview": preview}
