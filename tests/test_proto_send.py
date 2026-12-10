"""Generic protobuf sender: routing, echo capture, stage wiring, MCP builder.

No hardware and no broker: the job's protoMQ hooks (encode / decode / proto
source) are stubs, MQTT is a fake ``aiomqtt`` client and ``/api/echo`` is the
injector's ``_echo`` mock. Tests marked ``node`` additionally run the real
``SEND_JSON_JS`` / ``DECODE_FRAMES_JS`` against a built protoMQ checkout when
``HIL_PROTOMQ_DIR`` points at one (``npm ci && npm run import-protos`` done).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters import proto_send
from hil_controller.adapters.bench_stages import (
    BenchContext,
    StageError,
    run_stages,
    validate_stages,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.protomq_launcher import (
    DECODE_FRAMES_JS,
    SEND_JSON_JS,
    ProtomqLauncher,
    ProtomqLaunchError,
    _node_error,
)
from hil_controller.adapters.ws_display_json import build_display_message

REPO = Path(__file__).resolve().parents[1]
TFT = {
    "display_class": "tft", "name": "tft0", "driver": "ST7789",
    "spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42", "pin_dc": "D40",
            "pin_rst": "D41"},
    "width": 240, "height": 135, "rotation": 1, "text_size": 2,
}
ALPHA6 = {"ref": "api-v2", "sha": "7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8",
          "version": "2.0.0-alpha.6"}


# --------------------------------------------------------------------------- #
# routing helpers                                                             #
# --------------------------------------------------------------------------- #
def test_message_api_and_topics() -> None:
    assert proto_send.message_api("ws.display.B2D") == "v2"
    assert proto_send.message_api(".wippersnapper.signal.v1.DisplayRequest") == "v1"
    assert proto_send.v2_topics("hil", "u1") == ("hil/ws-b2d/u1", "hil/ws-d2b/u1")
    assert (proto_send.v1_topic("hil", "u1", "signals/broker/display")
            == "hil/wprsnpr/u1/signals/broker/display")
    assert proto_send.watch_topics("v1", "hil", "u1") == ["hil/wprsnpr/u1/#"]
    assert proto_send.is_reply("hil/ws-d2b/u1")
    assert proto_send.is_reply("hil/wprsnpr/u1/signals/device/display")
    assert not proto_send.is_reply("hil/wprsnpr/u1/signals/broker/display")


def _js_v1_map(text: str, name: str) -> dict[str, str]:
    block = re.search(name + r"\s*=\s*\{(.*?)\}", text, re.S)
    assert block, name
    pairs = re.findall(r"(\w+|'')\s*:\s*\[?\s*'(\w+)'(?:\s*,\s*'(\w+)')?", block.group(1))
    out = {}
    for key, first, second in pairs:
        out["" if key == "''" else key] = second or first  # protoMQ: [d2b, b2d]
    return out


def test_v1_subtopics_match_the_node_sender() -> None:
    assert _js_v1_map(SEND_JSON_JS, "V1_B2D") == proto_send.V1_B2D_SUBTOPICS


def test_v1_subtopics_match_vendored_protomq() -> None:
    js = REPO / "vendor" / "protomq" / "protobufs.js"
    if not js.is_file():
        pytest.skip("vendor/protomq submodule not checked out")
    assert _js_v1_map(js.read_text(encoding="utf-8"), "V1_SIGNAL_SUBTOPICS") == (
        proto_send.V1_B2D_SUBTOPICS
    )


def test_summarize_echo_splits_echo_replies_errors() -> None:
    frames = [
        {"topic": "hil/ws-b2d/u", "hex": "0a", "decoded": True, "json": {"checkin": {}}},
        {"topic": "hil/ws-b2d/u", "hex": "aabb", "decoded": True, "json": {"display": {}}},
        {"topic": "hil/ws-d2b/u", "hex": "52", "decoded": True,
         "json": {"error": {"component": {"message": "bad driver"}}}},
        {"topic": "hil/ws-d2b/u", "hex": "a2", "decoded": True, "json": {"i2c": {}}},
    ]
    s = proto_send.summarize_echo(sent_topic="hil/ws-b2d/u", sent_hex="aabb", decoded=frames)
    assert s["echoed"] and s["echo"]["json"] == {"display": {}}
    # the i2c frame does not answer a display send (A-29): it is other traffic
    assert len(s["replies"]) == 1 and len(s["errors"]) == 1
    assert [f["json"] for f in s["broker_other"]] == [{"checkin": {}}, {"i2c": {}}]


# --------------------------------------------------------------------------- #
# echo capture with a fake MQTT client                                        #
# --------------------------------------------------------------------------- #
class FakeMqtt:
    """aiomqtt.Client stand-in: publish() callbacks push frames into the queue."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.subs: list[str] = []

    def __call__(self, **kw: Any) -> FakeMqtt:
        self.kw = kw
        return self

    async def __aenter__(self) -> FakeMqtt:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def subscribe(self, topic: str) -> None:
        self.subs.append(topic)

    def push(self, topic: str, payload: bytes) -> None:
        self.queue.put_nowait(SimpleNamespace(topic=topic, payload=payload))

    @property
    def messages(self) -> Any:
        async def gen() -> Any:
            while True:
                yield await self.queue.get()

        return gen()


@pytest.fixture
def mqtt(monkeypatch: pytest.MonkeyPatch) -> FakeMqtt:
    fake = FakeMqtt()
    monkeypatch.setattr(
        proto_send, "aiomqtt", SimpleNamespace(Client=fake, MqttError=RuntimeError)
    )
    return fake


async def test_capture_subscribes_before_publishing(mqtt: FakeMqtt) -> None:
    order: list[str] = []

    async def publish() -> dict:
        order.append(f"publish after {list(mqtt.subs)}")
        mqtt.push("hil/ws-b2d/u", b"\xaa")
        mqtt.push("hil/ws-d2b/u", b"\x01")
        return {"status": "OK"}

    resp, frames = await proto_send.publish_with_capture(
        broker_host="127.0.0.1", mqtt_port=1884, topics=["hil/ws-b2d/u", "hil/ws-d2b/u"],
        publish=publish, timeout_s=0.2, settle_s=0,
    )
    assert resp == {"status": "OK"}
    assert order == ["publish after ['hil/ws-b2d/u', 'hil/ws-d2b/u']"]
    assert [(f["topic"], f["hex"]) for f in frames] == [
        ("hil/ws-b2d/u", "aa"), ("hil/ws-d2b/u", "01"),
    ]


# --------------------------------------------------------------------------- #
# stage wiring                                                                #
# --------------------------------------------------------------------------- #
def _ctx(lines: list[str], **kw: Any) -> BenchContext:
    transport = AsyncMock()
    return BenchContext(
        dut_transport=transport,
        hub_transport=transport,
        flash_serial_port="/dev/ttyACM0",
        artifact=Artifact(path="/tmp/combined.bin", kind="combined_bin", offset=0),
        emit=lines.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        **kw,
    )


def _encoder(api: str = "v2", suffix: str | None = None, hexv: str = "a20203") -> AsyncMock:
    async def encode(message_type: str, payload: dict) -> dict:
        return {
            "api": api, "type": message_type, "envelope": "x", "path": ["display"],
            "v1_topic_suffix": suffix, "hex": hexv, "normalized": {"display": payload},
        }

    return AsyncMock(side_effect=encode)


@pytest.fixture
def injector(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    import hil_controller.adapters.ws_i2c_inject as module

    inj = AsyncMock()
    inj.b2d_topic = MagicMock(side_effect=lambda uid: f"hil/ws-b2d/{uid}")
    inj._echo.return_value = {"status": "OK"}
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: inj)
    return inj


async def test_generic_v2_send_encodes_with_the_job_protomq(injector: AsyncMock) -> None:
    lines: list[str] = []
    enc = _encoder()
    payload = {"write": {"descriptor": {"spi": {"spi": {"pinCs": "D42"}}}, "message": "hi"}}
    await run_stages(
        [{"type": "inject_protobuf", "message_type": "ws.display.B2D", "payload_json": payload}],
        _ctx(lines, encode_message=enc, protomq_uid="u1"),
    )
    enc.assert_awaited_once_with("ws.display.B2D", payload)
    injector._echo.assert_awaited_once_with("hil/ws-b2d/u1", bytes.fromhex("a20203"))
    assert any("PROTO_SEND type=ws.display.B2D api=v2" in ln for ln in lines)
    assert any("INJECT_VERDICT published=true topic=hil/ws-b2d/u1" in ln for ln in lines)


async def test_encoder_field_error_fails_the_stage(injector: AsyncMock) -> None:
    enc = AsyncMock(side_effect=ProtomqLaunchError(
        "protobuf JSON encoding failed: ws.display.B2D.add.descriptor.spi.pin_dcx: "
        "unknown field of ws.display.SpiDescriptor"))
    with pytest.raises(StageError, match=r"add\.descriptor\.spi\.pin_dcx: unknown field"):
        await run_stages(
            [{"type": "inject_protobuf", "message_type": "ws.display.B2D",
              "payload_json": {"add": {}}}],
            _ctx([], encode_message=enc, protomq_uid="u1"),
        )
    injector._echo.assert_not_awaited()


async def test_v1_send_uses_v1_uid_and_subtopic(injector: AsyncMock) -> None:
    lines: list[str] = []
    enc = _encoder(api="v1", suffix="signals/broker/display", hexv="1a00")
    await run_stages(
        [{"type": "inject_protobuf", "message_type": "wippersnapper.display.v1.DisplayWrite",
          "payload_json": {"name": "tft0", "message": "hi"}}],
        _ctx(lines, encode_message=enc, protomq_uid="v2uid", protomq_uid_v1="v1uid"),
    )
    injector._echo.assert_awaited_once_with(
        "hil/wprsnpr/v1uid/signals/broker/display", bytes.fromhex("1a00")
    )


async def test_v1_send_waits_for_a_v1_checkin(
    injector: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hil_controller.adapters.bench_stages as stages

    v1 = AsyncMock()
    v1.wait_for_checkin.return_value = "seen-v1"
    monkeypatch.setattr(stages, "WsSignalInjector", lambda **kw: v1)
    ctx = _ctx([], encode_message=_encoder(api="v1", suffix="signals/broker/i2c"))
    await run_stages(
        [{"type": "inject_protobuf", "message_type": "wippersnapper.signal.v1.I2CRequest",
          "payload_json": {}}],
        ctx,
    )
    assert ctx.protomq_uid_v1 == "seen-v1"
    injector.wait_for_checkin.assert_not_awaited()  # never waits on the v2 topic
    assert injector._echo.await_args.args[0] == "hil/wprsnpr/seen-v1/signals/broker/i2c"


async def test_verify_checkin_keeps_a_v1_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as stages

    v1 = AsyncMock()
    v1.wait_for_checkin.return_value = "dut-v1"
    monkeypatch.setattr(stages, "WsSignalInjector", lambda **kw: v1)
    ctx = _ctx([])
    await run_stages([{"type": "verify_checkin", "proto": "v1", "checkin_timeout_s": 1}], ctx)
    assert ctx.protomq_uid_v1 == "dut-v1" and ctx.protomq_uid == ""


async def test_display_kind_builds_and_sends_via_encoder(injector: AsyncMock) -> None:
    lines: list[str] = []
    enc = _encoder()
    await run_stages(
        [{"type": "inject_protobuf", "kind": "display_add", "params": TFT}],
        _ctx(lines, encode_message=enc, protomq_uid="u1",
             protobuf_source=AsyncMock(return_value=ALPHA6)),
    )
    mtype, payload, _ = build_display_message("add", TFT)
    enc.assert_awaited_once_with(mtype, payload)
    assert any("display_add proto=alpha.6" in ln for ln in lines)


async def test_display_kind_refuses_a_broker_on_another_layout(injector: AsyncMock) -> None:
    src = AsyncMock(return_value={**ALPHA6, "version": "2.0.0-alpha.5", "sha": "0b22433bef"})
    with pytest.raises(StageError, match="expects Wippersnapper_Protobuf 2.0.0-alpha.6.*"
                                         "imported 2.0.0-alpha.5"):
        await run_stages(
            [{"type": "inject_protobuf", "kind": "display_add", "params": TFT}],
            _ctx([], encode_message=_encoder(), protomq_uid="u1", protobuf_source=src),
        )
    # alpha.5 params against that broker are fine.
    await run_stages(
        [{"type": "inject_protobuf", "kind": "display_add",
          "params": {**TFT, "proto": "alpha.5"}}],
        _ctx([], encode_message=_encoder(), protomq_uid="u1", protobuf_source=src),
    )


@pytest.mark.parametrize(("ref", "ok"), [("api-v2", True), ("7e536f8", True),
                                         ("7e536f8dda59", True), ("0b22433", False),
                                         ("main", False)])
async def test_stage_protobuf_ref_guard(injector: AsyncMock, ref: str, ok: bool) -> None:
    stage = {"type": "inject_protobuf", "payload_hex": "aa", "protobuf_ref": ref}
    ctx = _ctx([], protomq_uid="u1", protobuf_source=AsyncMock(return_value=ALPHA6))
    if ok:
        await run_stages([stage], ctx)
    else:
        with pytest.raises(StageError, match="differs from the job's broker protobuf_ref"):
            await run_stages([stage], ctx)


def test_validate_stages_checks_display_params_up_front() -> None:
    validate_stages([{"type": "inject_protobuf", "kind": "display_write",
                      "params": {"spi": TFT["spi"], "message": "x"}}])
    with pytest.raises(StageError, match=r"stage 0: .*params\.pin_sck: required"):
        validate_stages([{"type": "inject_protobuf", "kind": "display_write",
                          "params": {"spi": {"pin_cs": "D42"}, "message": "x"}}])


def test_message_type_needs_payload_json() -> None:
    with pytest.raises(StageError, match="message_type goes with payload_json"):
        asyncio.run(run_stages(
            [{"type": "inject_protobuf", "message_type": "ws.display.B2D", "payload_hex": "aa"}],
            _ctx([]),
        ))


# --------------------------------------------------------------------------- #
# echo through the stage                                                      #
# --------------------------------------------------------------------------- #
def _decoder() -> AsyncMock:
    async def decode(frames: list[dict]) -> list[dict]:
        out = []
        for f in frames:
            if f["hex"] == "ff":
                out.append({"topic": f["topic"], "hex": f["hex"], "decoded": False})
                continue
            name = "DeviceToBroker" if "/ws-d2b/" in f["topic"] else "BrokerToDevice"
            body = {"error": {"device": {}}} if f["hex"] == "52" else {"display": {"seen": True}}
            out.append({"topic": f["topic"], "decoded": True, "version": "v2",
                        "name": name, "json": body})
        return out

    return AsyncMock(side_effect=decode)


def _echo_stage(**extra: Any) -> dict[str, Any]:
    return {"type": "inject_protobuf", "message_type": "ws.display.B2D",
            "payload_json": {"write": {}}, "echo": {"timeout_s": 0.2, "settle_s": 0}, **extra}


async def test_echo_records_broker_view_and_replies(
    injector: AsyncMock, mqtt: FakeMqtt, tmp_path: Path
) -> None:
    async def broker_echo(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)  # the broker delivers what was sent
        mqtt.push("hil/ws-d2b/u1", b"\xa2")  # and the device answers
        return {"status": "OK"}

    injector._echo.side_effect = broker_echo
    lines: list[str] = []
    record = tmp_path / "proto-echo.jsonl"
    dec = _decoder()
    await run_stages(
        [_echo_stage()],
        _ctx(lines, encode_message=_encoder(), decode_protobuf=dec, protomq_uid="u1",
             proto_echo_path=str(record)),
    )
    assert mqtt.subs == ["hil/ws-b2d/u1", "hil/ws-d2b/u1"]
    dec.assert_awaited_once()
    verdict = next(ln for ln in lines if "PROTO_SEND_VERDICT" in ln)
    assert "echoed=true replies=1 errors=0 api=v2" in verdict
    assert any('PROTO_ECHO dir=b2d' in ln and '{"display":{"seen":true}}' in ln for ln in lines)
    assert any("PROTO_ECHO dir=d2b" in ln and "type=DeviceToBroker" in ln for ln in lines)
    rec = json.loads(record.read_text(encoding="utf-8").splitlines()[0])
    assert rec["echoed"] and rec["sent_hex"] == "a20203"
    assert rec["sent_json"] == {"display": {"write": {}}}
    assert rec["echo"]["json"] == {"display": {"seen": True}}
    assert len(rec["replies"]) == 1


async def test_echo_missing_fails_unless_soft(injector: AsyncMock, mqtt: FakeMqtt) -> None:
    ctx = _ctx([], encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1")
    with pytest.raises(StageError, match="never delivered the sent message"):
        await run_stages([_echo_stage()], ctx)
    lines: list[str] = []
    await run_stages(
        [_echo_stage(soft=True)],
        _ctx(lines, encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1"),
    )
    assert any("echoed=false" in ln for ln in lines)


async def test_echo_device_error_and_expect_reply(injector: AsyncMock, mqtt: FakeMqtt) -> None:
    async def error_reply(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)
        mqtt.push("hil/ws-d2b/u1", b"\x52")
        return {"status": "OK"}

    injector._echo.side_effect = error_reply
    ctx = _ctx([], encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1")
    with pytest.raises(StageError, match="device replied with ws.error"):
        await run_stages([_echo_stage()], ctx)

    async def silent(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)
        return {"status": "OK"}

    injector._echo.side_effect = silent
    lines: list[str] = []
    ok_ctx = _ctx(lines, encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1")
    await run_stages([_echo_stage()], ok_ctx)  # v2 display: no reply is success
    assert any("echoed=true replies=0" in ln for ln in lines)
    stage = _echo_stage(echo={"timeout_s": 0.2, "settle_s": 0, "expect_reply": True})
    with pytest.raises(StageError, match="no device reply"):
        await run_stages([stage], ok_ctx)


async def test_echo_undecodable_frames_are_logged_raw(
    injector: AsyncMock, mqtt: FakeMqtt
) -> None:
    async def junk(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)
        mqtt.push("hil/ws-d2b/u1", b"\xff")
        return {"status": "OK"}

    injector._echo.side_effect = junk
    lines: list[str] = []
    await run_stages(
        [_echo_stage()],
        _ctx(lines, encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1"),
    )
    assert any("PROTO_ECHO dir=d2b" in ln and "hex=ff" in ln for ln in lines)


# --------------------------------------------------------------------------- #
# launcher hooks                                                              #
# --------------------------------------------------------------------------- #
def _result(code: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(exit_status=code, stdout=stdout, stderr=stderr)


def _launcher(tp: AsyncMock) -> ProtomqLauncher:
    return ProtomqLauncher(
        controller_transport=tp, repo="r", ref="main", work_dir="/tmp/j/protomq",
        proto_ref="api-v2",
    )


async def test_launcher_encode_message_and_decode_frames() -> None:
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(stdout='{"hex":"0a","api":"v2"}'))
    out = await _launcher(tp).encode_message("ws.display.B2D", {"add": {}})
    assert out["hex"] == "0a"
    argv = tp.exec.call_args.args[0]
    assert argv == ["node", "--input-type=module", "-e", SEND_JSON_JS]
    # the JSON goes over stdin (argv is capped at 128 KiB per element on Linux)
    sent = json.loads(tp.exec.call_args.kwargs["stdin"])
    assert sent == {"type": "ws.display.B2D", "payload": {"add": {}}}
    tp.exec = AsyncMock(return_value=_result(stdout='[{"topic":"t","decoded":false}]'))
    assert await _launcher(tp).decode_frames([{"topic": "t", "hex": "00"}]) == [
        {"topic": "t", "decoded": False}
    ]
    assert tp.exec.call_args.args[0][3] == DECODE_FRAMES_JS
    assert json.loads(tp.exec.call_args.kwargs["stdin"]) == [{"topic": "t", "hex": "00"}]
    assert await _launcher(tp).decode_frames([]) == []


async def test_launcher_protobuf_source_reads_version_once() -> None:
    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=[_result(stdout="7e536f8dda\n"),
                                     _result(stdout="2.0.0-alpha.6\n")])
    launcher = _launcher(tp)
    src = await launcher.protobuf_source()
    assert src == {"ref": "api-v2", "sha": "7e536f8dda", "version": "2.0.0-alpha.6"}
    version_call = tp.exec.call_args_list[1]
    assert version_call.args[0] == ["git", "show", "HEAD:VERSION"]  # no `cat` (Windows)
    assert version_call.kwargs["cwd"] == "/tmp/j/Wippersnapper_Protobuf"
    assert await launcher.protobuf_source() == src
    assert tp.exec.await_count == 2


async def test_launcher_error_is_the_thrown_message() -> None:
    stderr = ("file:///x/[eval1]:75\n      throw Error(...)\n      ^\n\n"
              "Error: ws.display.B2D.add.name: string required\n    at normalize (x)\n")
    assert _node_error(stderr) == "ws.display.B2D.add.name: string required"
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(1, stderr=stderr))
    with pytest.raises(ProtomqLaunchError, match=r"add\.name: string required$"):
        await _launcher(tp).encode_message("ws.display.B2D", {"add": {"name": 1}})


# --------------------------------------------------------------------------- #
# MCP / job builder                                                           #
# --------------------------------------------------------------------------- #
def test_build_send_stage_generic_and_display() -> None:
    out = proto_send.build_send_stage(
        message_type="ws.i2c.B2D", payload={"probe": {}}, echo=True, protobuf_ref="api-v2"
    )
    assert out["stage"] == {"type": "inject_protobuf", "message_type": "ws.i2c.B2D",
                            "payload_json": {"probe": {}}, "echo": True}
    assert out["params"] == {"protobuf_ref": "api-v2"}
    disp = proto_send.build_send_stage(display_action="add", display=TFT, settle_s=5)
    assert disp["stage"]["kind"] == "display_add" and disp["stage"]["settle_s"] == 5
    assert disp["params"]["protobuf_ref"].startswith("7e536f8")
    assert disp["preview"]["message_type"] == "ws.display.B2D"
    v1 = proto_send.build_send_stage(display_action="add", display=TFT, api="v1")
    assert v1["stage"]["params"]["api"] == "v1" and v1["params"] == {}
    validate_stages([disp["stage"], v1["stage"]])
    with pytest.raises(ValueError, match="either message_type"):
        proto_send.build_send_stage()
    with pytest.raises(ValueError, match="fully-qualified"):
        proto_send.build_send_stage(message_type="B2D", payload={})


async def test_mcp_proto_send_stage_tool() -> None:
    pytest.importorskip("mcp")
    import httpx
    from mcp.shared.memory import create_connected_server_and_client_session

    from hil_controller.mcp_server import ControllerClient, create_server

    server = create_server(ControllerClient(
        "http://bench", "token", transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ))
    async with create_connected_server_and_client_session(server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert tools["proto_send_stage"].annotations.readOnlyHint
        ok = await session.call_tool(
            "proto_send_stage", {"display_action": "write",
                                 "display": {"spi": TFT["spi"], "message": "hi"}, "echo": True},
        )
        assert not ok.isError
        body = json.loads(ok.content[0].text)
        assert body["stage"]["kind"] == "display_write" and body["stage"]["echo"] is True
        bad = await session.call_tool(
            "proto_send_stage", {"display_action": "write",
                                 "display": {"spi": {"pin_cs": "D42"}, "message": "hi"}},
        )
        assert bad.isError and "pin_sck" in bad.content[0].text


# --------------------------------------------------------------------------- #
# the real node scripts (optional: needs a built protoMQ)                     #
# --------------------------------------------------------------------------- #
PROTOMQ_DIR = os.environ.get("HIL_PROTOMQ_DIR", "")
node = pytest.mark.skipif(
    not (PROTOMQ_DIR and (Path(PROTOMQ_DIR) / "node_modules").is_dir()
         and (Path(PROTOMQ_DIR) / "protobufs" / "bundle.json").is_file()),
    reason="set HIL_PROTOMQ_DIR to a protoMQ checkout after npm ci + import-protos",
)


def _node(script: str, arg: Any) -> subprocess.CompletedProcess[str]:
    """Run a sender script the way the launcher does: JSON on stdin."""
    return subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(arg), cwd=PROTOMQ_DIR, capture_output=True, text=True, check=False,
    )


@node
@pytest.mark.parametrize("action", ["add", "write", "remove", "modify"])
def test_node_sender_matches_python_protobuf(action: str) -> None:
    """protoMQ's encoding of a builder message == python-protobuf's, byte for byte."""
    from google.protobuf import json_format

    from tests.test_ws_display_json import _cls

    params = TFT if action != "write" else {"spi": TFT["spi"], "message": "hi"}
    if action == "remove":
        params = {"spi": TFT["spi"]}
    mtype, payload, _ = build_display_message(action, params)
    run = _node(SEND_JSON_JS, {"type": mtype, "payload": payload})
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["path"] == ["display"] and out["envelope"] == "ws.signal.BrokerToDevice"
    envelope = _cls("alpha.6", "ws.signal.BrokerToDevice")
    expected = json_format.ParseDict({"display": payload}, envelope()).SerializeToString()
    assert bytes.fromhex(out["hex"]) == expected


@node
@pytest.mark.parametrize(
    "smuggled",
    [
        # __proto__ would otherwise reach the prototype setter and smuggle an
        # unvalidated descriptor into the encoded message.
        {"message": "x", "__proto__": {"descriptor": {"spi": {}}}},
        {"message": "x", "constructor": "y"},
        {"message": "x", "toString": "y"},
        {"message": "x", "hasOwnProperty": "y"},
    ],
)
def test_node_sender_rejects_object_prototype_keys(smuggled: dict[str, Any]) -> None:
    # Python's json.dumps emits "__proto__" as a plain key, as an HTTP client would.
    run = _node(SEND_JSON_JS, {"type": "ws.display.B2D", "payload": {"write": smuggled}})
    assert run.returncode != 0, run.stdout
    err = _node_error(run.stderr)
    assert err.startswith("ws.display.B2D.write."), err
    assert "reserved key" in err or "unknown field" in err


@node
def test_node_sender_wraps_by_schema_and_names_bad_fields() -> None:
    write = _node(SEND_JSON_JS, {"type": "ws.display.Write",
                                 "payload": {"descriptor": {"spi": {"spi": {"pin_cs": "D4"}}},
                                             "message": "x"}})
    assert json.loads(write.stdout)["path"] == ["display", "write"]  # snake_case accepted
    v1 = _node(SEND_JSON_JS, {"type": "wippersnapper.display.v1.DisplayWrite",
                              "payload": {"name": "t", "message": "x"}})
    assert json.loads(v1.stdout)["v1_topic_suffix"] == "signals/broker/display"
    bad = _node(SEND_JSON_JS, {"type": "ws.display.B2D",
                               "payload": {"add": {"configDisplay": {"hide_bar": True}}}})
    assert bad.returncode != 0
    assert _node_error(bad.stderr).startswith(
        "ws.display.B2D.add.configDisplay.hide_bar: unknown field of ws.display.DisplayProperties"
    )


@node
def test_node_decoder_reads_frames_by_topic() -> None:
    _, payload, _ = build_display_message("write", {"spi": TFT["spi"], "message": "hi"})
    enc = json.loads(_node(SEND_JSON_JS, {"type": "ws.display.B2D", "payload": payload}).stdout)
    dec = json.loads(_node(DECODE_FRAMES_JS, [{"topic": "hil/ws-b2d/u", "hex": enc["hex"]},
                                              {"topic": "x/y", "hex": "00"}]).stdout)
    assert dec[0]["decoded"] and dec[0]["json"]["display"]["write"]["message"] == "hi"
    assert dec[1] == {"topic": "x/y", "hex": "00", "decoded": False}


# --------------------------------------------------------------------------- #
# reserved JSON keys are refused before node runs (covered in CI)             #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("key", ["__proto__", "constructor", "prototype"])
def test_reserved_keys_refused_at_submit(key: str) -> None:
    payload = {"write": {"message": "x", "list": [{key: {"descriptor": {}}}]}}
    assert proto_send.reserved_key_path(payload) == f"payload_json.write.list[0].{key}"
    with pytest.raises(ValueError, match=re.escape(f"payload.write.list[0].{key}: reserved key")):
        proto_send.build_send_stage(message_type="ws.display.B2D", payload=payload)
    stage = {"type": "inject_protobuf", "message_type": "ws.display.B2D", "payload_json": payload}
    with pytest.raises(StageError, match="reserved key, not a protobuf field"):
        validate_stages([stage])
    assert proto_send.reserved_key_path({"write": {"message": "__proto__"}}) is None


# --------------------------------------------------------------------------- #
# echo replies are tied to the send                                           #
# --------------------------------------------------------------------------- #
async def test_capture_ignores_frames_that_arrived_before_the_send(mqtt: FakeMqtt) -> None:
    # A late ws.error from an earlier stage and some unrelated D2B traffic are
    # already queued when the capture starts: neither is a reply to this send.
    mqtt.push("hil/ws-d2b/u", b"\x52")
    mqtt.push("hil/ws-d2b/u", b"\x01")

    async def publish() -> dict:
        mqtt.push("hil/ws-b2d/u", b"\xaa")
        mqtt.push("hil/ws-d2b/u", b"\x02")
        return {"status": "OK"}

    stats: dict[str, Any] = {}
    _, frames = await proto_send.publish_with_capture(
        broker_host="127.0.0.1", mqtt_port=1884, topics=["hil/ws-b2d/u", "hil/ws-d2b/u"],
        publish=publish, timeout_s=0.2, settle_s=0, stats=stats,
    )
    assert [f["hex"] for f in frames] == ["aa", "02"]
    assert stats == {"ignored_before_send": 2}


async def test_echo_stage_does_not_fail_on_an_earlier_error(
    injector: AsyncMock, mqtt: FakeMqtt
) -> None:
    async def broker_echo(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)
        return {"status": "OK"}

    injector._echo.side_effect = broker_echo
    mqtt.push("hil/ws-d2b/u1", b"\x52")  # ws.error from before this stage's send
    lines: list[str] = []
    await run_stages(
        [_echo_stage()],
        _ctx(lines, encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1"),
    )
    assert any("echoed=true replies=0 errors=0" in ln for ln in lines)
    assert any("ignored 1 frame(s) that arrived before the send" in ln for ln in lines)


def test_echo_default_window_is_longer_for_an_epd_add() -> None:
    from hil_controller.adapters.bench_stages import _echo_default_timeout

    epd = {"type": "inject_protobuf", "kind": "display_add", "params": {"display_class": "epd"}}
    tft = {"type": "inject_protobuf", "kind": "display_add", "params": {"display_class": "tft"}}
    assert _echo_default_timeout(epd) == 20.0
    assert _echo_default_timeout(tft) == 5.0
    assert _echo_default_timeout({"type": "inject_protobuf", "message_type": "x"}) == 5.0


async def test_proto_echo_jsonl_is_masked(
    injector: AsyncMock, mqtt: FakeMqtt, tmp_path: Path
) -> None:
    secret = "aio_SuperSecretKey123"

    async def broker_echo(topic: str, payload: bytes) -> dict:
        mqtt.push(topic, payload)
        return {"status": "OK"}

    injector._echo.side_effect = broker_echo
    record = tmp_path / "proto-echo.jsonl"
    ctx = _ctx([], encode_message=_encoder(), decode_protobuf=_decoder(), protomq_uid="u1",
               proto_echo_path=str(record))
    ctx.secrets = {"IO_KEY": secret}
    stage = _echo_stage(payload_json={"write": {"message": f"key={secret}"}})
    await run_stages([stage], ctx)
    text = record.read_text(encoding="utf-8")
    assert secret not in text
    json.loads(text.splitlines()[0])  # still valid JSON


# --------------------------------------------------------------------------- #
# #44 review follow-ups (A-25, A-28)                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kw", [{"proto": "alpha.6"}, {"api": "v1"}])
def test_generic_send_refuses_display_layout_args(kw: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="proto / api select a display builder layout"):
        proto_send.build_send_stage(message_type="ws.display.B2D", payload={}, **kw)


V1_DISPLAY_TOPIC = "hil/wprsnpr/u/signals/device/display"
V1_I2C_TOPIC = "hil/wprsnpr/u/signals/device/i2c"


@pytest.mark.parametrize(
    ("topic", "body", "reason"),
    [
        (V1_DISPLAY_TOPIC, {"displayAdded": {"name": "t"}}, "displayAdded.didAdd=false"),
        (V1_DISPLAY_TOPIC, {"displayAdded": {"name": "t", "didAdd": False}},
         "displayAdded.didAdd=false"),
        (V1_DISPLAY_TOPIC, {"displayRemoved": {"name": "t"}}, "displayRemoved.didRemove=false"),
        (V1_I2C_TOPIC,
         {"respI2cDeviceInit": {"i2cDeviceAddress": 60,
                                "busResponse": "BUS_RESPONSE_DEVICE_INIT_FAIL"}},
         "respI2cDeviceInit.busResponse=BUS_RESPONSE_DEVICE_INIT_FAIL"),
        (V1_I2C_TOPIC,
         {"respI2cDeviceInit": {"i2cDeviceAddress": 60,
                                "busResponse": "BUS_RESPONSE_UNSUPPORTED_SENSOR"}},
         "respI2cDeviceInit.busResponse=BUS_RESPONSE_UNSUPPORTED_SENSOR"),
        (V1_I2C_TOPIC, {"respI2cDeviceDeinit": {"i2cDeviceAddress": 60}},
         "respI2cDeviceDeinit.busResponse=BUS_RESPONSE_UNSPECIFIED"),
        (V1_I2C_TOPIC, {"respI2cScan": {"busResponse": "BUS_RESPONSE_ERROR_PULLUPS"}},
         "respI2cScan.busResponse=BUS_RESPONSE_ERROR_PULLUPS"),
        ("hil/ws-d2b/u", {"error": {"component": {}}}, "ws.error"),
    ],
)
def test_summarize_echo_flags_v1_failure_replies(
    topic: str, body: dict[str, Any], reason: str
) -> None:
    frame = {"topic": topic, "hex": "00", "decoded": True, "json": body}
    s = proto_send.summarize_echo(sent_topic="x", sent_hex="aa", decoded=[frame])
    assert s["replies"] == [frame]
    assert [e["error_reason"] for e in s["errors"]] == [reason]


@pytest.mark.parametrize(
    ("topic", "body"),
    [
        (V1_DISPLAY_TOPIC, {"displayAdded": {"name": "t", "didAdd": True}}),
        (V1_DISPLAY_TOPIC, {"displayRemoved": {"name": "t", "didRemove": True}}),
        (V1_I2C_TOPIC, {"respI2cDeviceInit": {"i2cDeviceAddress": 60,
                                              "busResponse": "BUS_RESPONSE_SUCCESS"}}),
        (V1_I2C_TOPIC, {"respI2cDeviceEvent": {"i2cDeviceAddress": 60}}),
        ("hil/ws-d2b/u", {"checkin": {}}),
    ],
)
def test_summarize_echo_v1_success_replies_are_not_errors(
    topic: str, body: dict[str, Any]
) -> None:
    frame = {"topic": topic, "hex": "00", "decoded": True, "json": body}
    s = proto_send.summarize_echo(sent_topic="x", sent_hex="aa", decoded=[frame])
    assert s["replies"] == [frame] and s["errors"] == []


def _camel_js() -> str:
    line = next(ln for ln in SEND_JSON_JS.splitlines() if ln.startswith("const camel = "))
    return line


#: protobufjs util.camelCase: first character kept, then _<a-z> -> upper case.
CAMEL_CASES = {
    "pin_sck": "pinSck", "hide_status_bar": "hideStatusBar", "rgb_565": "rgb_565",
    "pin_d0": "pinD0", "a_b_c": "aBC", "_private": "_private", "already": "already",
}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_node_camel_matches_protobufjs_rule() -> None:
    keys = json.dumps(list(CAMEL_CASES))
    script = _camel_js() + f"\nconsole.log(JSON.stringify({keys}.map(camel)));"
    run = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == list(CAMEL_CASES.values())


@node
def test_node_camel_matches_installed_protobufjs() -> None:
    keys = json.dumps(list(CAMEL_CASES))
    script = (
        "import pb from 'protobufjs';\n" + _camel_js()
        + f"\nconst keys = {keys};\n"
        + "console.log(JSON.stringify(keys.map(k => [camel(k), pb.util.camelCase(k)])));"
    )
    run = subprocess.run(["node", "--input-type=module", "-e", script], cwd=PROTOMQ_DIR,
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    for ours, theirs in json.loads(run.stdout):
        assert ours == theirs


@node
def test_node_decoder_takes_frames_beyond_the_argv_limit() -> None:
    """64 frames of 4 KiB are ~512 KiB of JSON: more than Linux allows in one
    argv element (128 KiB), fine over stdin."""
    frames = [{"topic": "x/y", "hex": "00" * 4096} for _ in range(64)]
    run = _node(DECODE_FRAMES_JS, frames)
    assert run.returncode == 0, run.stderr
    assert len(json.loads(run.stdout)) == 64


# --------------------------------------------------------------------------- #
# A-29: only frames that answer the sent message are replies                  #
# --------------------------------------------------------------------------- #
B2D, D2B = "hil/ws-b2d/u", "hil/ws-d2b/u"
DISPLAY_ADD = {"display": {"add": {"name": "tft0", "descriptor": {
    "spi": {"spi": {"pinSck": "D36", "pinCs": "D42"}, "pinDc": "D40"}}}}}


def _frames(sent: dict[str, Any], *d2b: Any, topic: str = B2D) -> list[dict[str, Any]]:
    frames = [{"topic": topic, "hex": "aa", "decoded": True, "json": sent}]
    for i, body in enumerate(d2b):
        reply_topic = D2B if topic == B2D else body[0]
        json_body = body if topic == B2D else body[1]
        if json_body is None:
            frames.append({"topic": reply_topic, "hex": f"{i:02x}", "decoded": False})
        else:
            frames.append({"topic": reply_topic, "hex": f"{i:02x}", "decoded": True,
                           "json": json_body})
    return frames


def _split(frames: list[dict[str, Any]], topic: str = B2D) -> tuple[list[Any], list[Any]]:
    s = proto_send.summarize_echo(sent_topic=topic, sent_hex="aa", decoded=frames)
    assert s["echoed"]
    return [f.get("json") for f in s["replies"]], [f.get("json") for f in s["broker_other"]]


def test_v2_display_send_ignores_unrelated_device_traffic() -> None:
    unrelated = [
        {"telemetry": {"rssi": -60}},
        {"i2c": {"event": {"address": 0x44}}},
        {"digital": {"event": {"pin": "D5", "value": True}}},
        {"checkin": {"request": {}}},
        {"error": {"component": {"spi": {"pinCs": "D9"}, "message": "other display"}}},
    ]
    replies, other = _split(_frames(DISPLAY_ADD, *unrelated))
    assert replies == []
    assert other == unrelated


def test_v2_display_send_counts_its_own_and_device_errors() -> None:
    own = {"error": {"component": {"spi": {"pinCs": "D42"}, "message": "init failed"}}}
    device = {"error": {"device": {"message": "out of memory"}}}
    bare = {"error": {"component": {"message": "no descriptor"}}}
    replies, other = _split(_frames(DISPLAY_ADD, {"telemetry": {}}, own, device, bare))
    assert replies == [own, device, bare]
    assert other == [{"telemetry": {}}]
    s = proto_send.summarize_echo(sent_topic=B2D, sent_hex="aa",
                                  decoded=_frames(DISPLAY_ADD, own))
    assert [e["error_reason"] for e in s["errors"]] == ["ws.error"]


def test_v2_i2c_error_is_matched_by_address() -> None:
    sent = {"display": {"add": {"descriptor": {"i2c": {"addressSpace": {}, "address": 0x3C}}}}}
    own = {"error": {"component": {"i2c": {"address": 0x3C}}}}
    other_dev = {"error": {"component": {"i2c": {"address": 0x44}}}}
    replies, other = _split(_frames(sent, own, other_dev))
    assert replies == [own] and other == [other_dev]


def test_v2_component_error_counts_when_the_send_has_no_bus_identity() -> None:
    sent = {"pixels": {"add": {"pin": "D5"}}}
    err = {"error": {"component": {"spi": {"pinCs": "D9"}}}}
    replies, _ = _split(_frames(sent, err))
    assert replies == [err]


def test_v2_same_arm_answers_but_events_do_not() -> None:
    sent = {"i2c": {"scan": {}}}
    probed = {"i2c": {"probed": {"addresses": [0x44]}}}
    event = {"i2c": {"event": {"address": 0x44}}}
    replies, other = _split(_frames(sent, probed, event))
    assert replies == [probed] and other == [event]


def test_undecoded_device_frame_still_counts() -> None:
    replies, other = _split(_frames(DISPLAY_ADD, None))
    assert replies == [None] and other == []


def test_v2_unknown_sent_arm_keeps_non_event_frames() -> None:
    # echo not decoded: the sent arm is unknown, so any non-event D2B counts
    frames = [{"topic": B2D, "hex": "aa", "decoded": False},
              {"topic": D2B, "hex": "01", "decoded": True, "json": {"checkin": {}}},
              {"topic": D2B, "hex": "02", "decoded": True, "json": {"analog": {"event": {}}}}]
    replies, other = _split(frames)
    assert replies == [{"checkin": {}}] and other == [{"analog": {"event": {}}}]


V1_PREFIX = "hil/wprsnpr/u"


def test_v1_display_send_counts_only_display_responses() -> None:
    sent_topic = f"{V1_PREFIX}/signals/broker/display"
    frames = _frames(
        {"displayAdd": {"name": "tft0"}},
        (f"{V1_PREFIX}/signals/device/display", {"displayAdded": {"name": "tft0", "didAdd": True}}),
        (f"{V1_PREFIX}/signals/device/i2c",
         {"respI2cDeviceEvent": {"i2cDeviceAddress": 0x44}}),
        (f"{V1_PREFIX}/signals/device/pinConfigComplete", {}),
        (f"{V1_PREFIX}/info/status/device/complete", {}),
        topic=sent_topic,
    )
    replies, other = _split(frames, sent_topic)
    assert replies == [{"displayAdded": {"name": "tft0", "didAdd": True}}]
    assert len(other) == 3


def test_v1_i2c_send_skips_sensor_events() -> None:
    sent_topic = f"{V1_PREFIX}/signals/broker/i2c"
    init = {"respI2cDeviceInit": {"i2cDeviceAddress": 0x3C,
                                  "busResponse": "BUS_RESPONSE_SUCCESS"}}
    event = {"respI2cDeviceEvent": {"i2cDeviceAddress": 0x44}}
    frames = _frames({"reqI2cDeviceInit": {}},
                     (f"{V1_PREFIX}/signals/device/i2c", init),
                     (f"{V1_PREFIX}/signals/device/i2c", event),
                     topic=sent_topic)
    replies, other = _split(frames, sent_topic)
    assert replies == [init] and other == [event]

