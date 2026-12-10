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
from dataclasses import dataclass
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


_V1_BROKER = "/signals/broker"
_V1_DEVICE = "/signals/device"
#: v1 reply arms that are unsolicited device traffic, never an answer.
_V1_UNSOLICITED = ("respI2cDeviceEvent",)


@dataclass(frozen=True)
class SentMessage:
    """What an echo capture sent, as far as reply matching needs it.

    ``api`` is ``v1`` / ``v2``. ``arm``: the v2 ``BrokerToDevice`` field (from
    the decoded echo, ``None`` when the echo was not seen or not decoded) or the
    v1 ``signals/broker/<sub>`` subtopic (``""`` for the bare topic).
    ``spi_cs`` / ``i2c_addresses``: every SPI chip select and I2C address in the
    sent message, used to tie a v2 component error to it.
    """

    api: str
    arm: str | None
    spi_cs: frozenset[str] = frozenset()
    i2c_addresses: frozenset[int] = frozenset()

    @classmethod
    def of(cls, sent_topic: str, echo: dict[str, Any] | None) -> SentMessage:
        body = echo.get("json") if echo and echo.get("decoded") else None
        cs: set[str] = set()
        addresses: set[int] = set()
        _collect_ids(body, cs, addresses)
        if "/wprsnpr/" in sent_topic:
            head, sep, tail = sent_topic.partition(_V1_BROKER)
            arm = tail.strip("/") if sep else None
            return cls("v1", arm, frozenset(cs), frozenset(addresses))
        arm = next(iter(body), None) if isinstance(body, dict) and len(body) == 1 else None
        return cls("v2", arm, frozenset(cs), frozenset(addresses))


def _collect_ids(obj: Any, cs: set[str], addresses: set[int], parent: str = "") -> None:
    """SPI ``pinCs`` values and I2C ``address`` values anywhere in *obj*."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "pinCs" and isinstance(value, str):
                cs.add(value)
            elif key == "address" and parent == "i2c" and isinstance(value, int):
                addresses.add(value)
            else:
                _collect_ids(value, cs, addresses, key)
    elif isinstance(obj, list):
        for value in obj:
            _collect_ids(value, cs, addresses, parent)


def _error_is_for(sent: SentMessage, error: Any) -> bool:
    """Whether a v2 ``ws.error`` D2B concerns the sent message.

    A device-level error always does. A component error does unless it names
    an SPI chip select / I2C address and the sent message carries chip selects /
    addresses, none of them equal (nothing to compare = it counts).
    """
    component = error.get("component") if isinstance(error, dict) else None
    if not isinstance(component, dict):
        return True
    spi = component.get("spi")
    if isinstance(spi, dict) and spi.get("pinCs") and sent.spi_cs:
        return spi["pinCs"] in sent.spi_cs
    i2c = component.get("i2c")
    if isinstance(i2c, dict) and isinstance(i2c.get("address"), int) and sent.i2c_addresses:
        return i2c["address"] in sent.i2c_addresses
    return True


def answers_sent(sent: SentMessage, frame: dict[str, Any]) -> bool:
    """Whether a device frame answers the sent message (A-29).

    - v2: a ``ws.error`` for the sent component (:func:`_error_is_for`), or the
      same ``DeviceToBroker`` arm as the sent ``BrokerToDevice`` one (``i2c`` ->
      ``i2c.probed``, ``checkin`` -> ``checkin``) except ``*.event`` (sensor /
      pin events are unsolicited). A v2 display has no D2B arm, so only its
      errors answer it. With the sent arm unknown, every non-event frame does.
    - v1: a frame on ``signals/device/<sub>`` for the sent ``<sub>``, except
      unsolicited arms (``I2CResponse.respI2cDeviceEvent``).

    A frame that could not be decoded still counts (it can't be classified).
    """
    topic = frame.get("topic", "")
    body = frame.get("json") if frame.get("decoded") else None
    if sent.api == "v1":
        head, sep, tail = topic.partition(_V1_DEVICE)
        if not sep or (sent.arm is not None and tail.strip("/") != sent.arm):
            return False
        return not (isinstance(body, dict) and any(k in body for k in _V1_UNSOLICITED))
    if not isinstance(body, dict):
        return True  # undecoded: can't classify it, so it still counts
    if "error" in body:
        return _error_is_for(sent, body["error"])
    arm = next(iter(body), None)
    inner = body.get(arm) if arm else None
    if isinstance(inner, dict) and "event" in inner:
        return False
    return sent.arm is None or arm == sent.arm


def summarize_echo(
    *,
    sent_topic: str,
    sent_hex: str,
    decoded: list[dict[str, Any]],
) -> dict[str, Any]:
    """Split decoded frames into the echo of the sent message, other broker
    traffic, device replies and device errors.

    ``decoded`` entries are ``{topic, hex?, decoded, name?, json?, t_s?}``
    (protomq ``decodeByTopic`` output merged with the raw frame). Only device
    frames that answer the sent message count as replies (see
    :func:`answers_sent`); other device traffic in the window (telemetry,
    sensor events, another component's error) goes to ``broker_other`` with
    the broker's own frames. A reply is an error when :func:`reply_error` says
    so (v2 ``ws.error``, v1 failed ``DisplayResponse`` / ``I2CResponse``); its
    frame gets ``"error_reason"``.
    """
    echo: dict[str, Any] | None = None
    for frame in decoded:
        if frame.get("topic") == sent_topic and frame.get("hex") == sent_hex:
            echo = frame
            break
    sent = SentMessage.of(sent_topic, echo)
    broker_other: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for frame in decoded:
        if frame is echo:
            continue
        topic = frame.get("topic", "")
        if is_reply(topic) and answers_sent(sent, frame):
            replies.append(frame)
            why = reply_error(frame.get("json"))
            if why:
                errors.append({**frame, "error_reason": why})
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
