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
) -> tuple[Any, list[dict[str, Any]]]:
    """Subscribe to *topics*, settle, ``await publish()``, collect frames.

    Returns ``(publish_result, frames)``; each frame is
    ``{"topic", "hex", "t_s"}`` (seconds after publishing).
    """
    if not _AIOMQTT_AVAILABLE:
        raise EchoError("aiomqtt not installed; cannot capture the echo")
    loop = asyncio.get_running_loop()
    frames: list[dict[str, Any]] = []
    result: Any = None
    published = False
    try:
        async with aiomqtt.Client(hostname=broker_host, port=mqtt_port) as client:
            for topic in topics:
                await client.subscribe(topic)
            if settle_s > 0:
                await asyncio.sleep(settle_s)
            result = await publish()  # HTTP errors propagate unchanged
            published = True
            started = loop.time()
            messages = aiter(client.messages)
            while len(frames) < MAX_FRAMES:
                remaining = started + timeout_s - loop.time()
                if remaining <= 0:
                    break
                try:
                    message = await asyncio.wait_for(anext(messages), timeout=remaining)
                except (TimeoutError, StopAsyncIteration):
                    break
                data = message.payload
                if isinstance(data, str):
                    data = data.encode("latin1")
                if not isinstance(data, (bytes, bytearray)):
                    continue
                frames.append(
                    {
                        "topic": str(message.topic),
                        "hex": bytes(data).hex(),
                        "t_s": round(loop.time() - started, 3),
                    }
                )
    except (aiomqtt.MqttError, OSError) as exc:
        if published:
            # Sent, but the subscriber dropped: keep what was captured.
            log.warning("echo capture ended early: %s", exc)
            return result, frames
        raise EchoError(f"echo capture could not subscribe on the broker: {exc}") from exc
    return result, frames


def summarize_echo(
    *,
    sent_topic: str,
    sent_hex: str,
    decoded: list[dict[str, Any]],
) -> dict[str, Any]:
    """Split decoded frames into the echo of the sent message, other broker
    traffic, device replies and device errors.

    ``decoded`` entries are ``{topic, hex?, decoded, name?, json?, t_s?}``
    (protomq ``decodeByTopic`` output merged with the raw frame).
    """
    echo: dict[str, Any] | None = None
    broker_other: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for frame in decoded:
        topic = frame.get("topic", "")
        if is_reply(topic):
            replies.append(frame)
            body = frame.get("json") or {}
            if isinstance(body, dict) and "error" in body:
                errors.append(frame)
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
        if not message_type or not _TYPE_NAME.fullmatch(message_type):
            raise ValueError(
                "message_type must be a fully-qualified protobuf message name, e.g. "
                "ws.display.B2D or wippersnapper.signal.v1.DisplayRequest"
            )
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object for message_type")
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
