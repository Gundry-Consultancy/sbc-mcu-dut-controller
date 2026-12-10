"""Protocol and controller-contract tests; no real hardware or provider keys."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session

from hil_controller.job_profiles import PUBLIC_SECRETS, AgentJob, build_job
from hil_controller.mcp_server import ControllerClient, SkillStore, create_server, http_app


def spec(**changes):
    return AgentJob.model_validate(
        {"runtime": "wippersnapper-arduino", "device_id": "dut", **changes}
    )


def test_public_defaults_do_not_read_environment(monkeypatch):
    monkeypatch.setenv("IO_KEY", "never-use-operator-key")
    request = build_job(spec())
    assert request["secrets"] == PUBLIC_SECRETS
    assert request["params"]["stages"][-1] == {"type": "verify_checkin"}
    assert "firmware" not in request["params"]


@pytest.mark.parametrize(
    "mode,host",
    [("production", "io.adafruit.com"), ("staging", "io.adafruit.us"), ("dev-lan", "dev.local")],
)
@pytest.mark.parametrize(
    "runtime", ["wippersnapper-arduino", "wippersnapper-python", "circuitpython"]
)
def test_external_routing(mode, host, runtime):
    extra = {"broker_host": host, "broker_port": 1883} if mode == "dev-lan" else {}
    extra.update(
        {
            "source": {"repo": "https://example.org/client.git", "ref": "main"},
            "params": {"entry": "python", "args": ["test_live.py"]},
        }
        if runtime == "wippersnapper-python"
        else {}
    )
    if runtime == "circuitpython":
        extra["files"] = {"code.py": "print('success')"}
    request = build_job(
        spec(
            runtime=runtime,
            broker=mode,
            expect_serial="success",
            secrets={"IO_USERNAME": "account", "IO_KEY": "live-test-example"},
            **extra,
        )
    )
    params = request["params"]
    assert "protomq" not in params
    assert "launch_protomq" not in params
    if runtime == "wippersnapper-python":
        assert params["extra_env"]["MQTT_HOST"] == host
    else:
        writes = [s for s in params["stages"] if s["type"].startswith("write_")]
        assert writes[0]["io_url"] == host
        assert writes[0]["io_port"] == (1883 if mode == "dev-lan" else 8883)


@pytest.mark.parametrize(
    "changes",
    [
        {"broker": "production"},
        {"broker": "staging", "secrets": {"IO_KEY": "key"}},
        {"broker": "dev-lan", "secrets": {"IO_USERNAME": "user", "IO_KEY": "key"}},
        {"broker_host": "io.adafruit.com"},
        {"secrets": {"IO_KEY": "live-key"}},
        {"params": {"protomq": {"launch_on": "controller"}}},
        {"params": {"extra_env": {"MQTT_HOST": "wrong"}}},
        {"params": {"stages": []}},
        {"params": {"stages": [{"type": "write_secrets_msc", "io_url": "wrong"}]}},
    ],
)
def test_bad_or_ambiguous_credentials_and_routing_rejected(changes):
    with pytest.raises(ValueError):
        build_job(spec(**changes))


def test_python_default_uses_controller_broker():
    request = build_job(
        spec(
            runtime="wippersnapper-python",
            source={"repo": "https://example.org/client.git", "ref": "commit"},
            params={"entry": "python", "args": ["test_checkin.py"]},
        )
    )
    assert request["script"] == "pytest-suite"
    assert request["params"]["protomq"] == {"launch_on": "controller"}
    assert request["params"]["secrets_format"] == "env"


def test_circuitpython_local_broker_precedes_deployment():
    request = build_job(
        spec(runtime="circuitpython", files={"code.py": "print('ok')"}, expect_serial="ok")
    )
    stages = request["params"]["stages"]
    assert stages[0]["type"] == "launch_protomq"
    assert stages[-1]["type"] == "assert_serial"
    assert not any(s["type"] == "write_secrets_msc" for s in stages)


def test_live_skills_update_and_traversal(tmp_path):
    path = tmp_path / "hil-new" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("first")
    skills = SkillStore(tmp_path)
    before = skills.catalog()
    path.write_text("updated next week")
    assert before != skills.catalog()
    assert skills.read("hil-new") == "updated next week"
    with pytest.raises(ValueError):
        skills.read("../run/controller.env")


async def test_protocol_discovery_preview_submit_poll_and_assets():
    received = []

    def backend(request):
        received.append(request)
        assert request.headers["authorization"] == "Bearer controller-example-token"
        if request.url.path.endswith("/wait"):
            return httpx.Response(
                200, json={"state": "finished", "result": "pass", "next_since": 7}
            )
        if request.url.path.endswith("/download"):
            return httpx.Response(200, text="SERIAL_ASSERT_VERDICT ok=true")
        return httpx.Response(202, json={"id": "job-1"})

    server = create_server(
        ControllerClient(
            "http://bench", "controller-example-token", transport=httpx.MockTransport(backend)
        )
    )
    async with create_connected_server_and_client_session(server) as session:
        listing = await session.list_tools()
        names = {t.name: t for t in listing.tools}
        assert names["submit_job"].annotations.destructiveHint
        assert names["prepare_job"].annotations.readOnlyHint
        assert "free4all" in json.dumps(names["submit_job"].inputSchema)
        preview = await session.call_tool("prepare_job", {"job": spec().model_dump(mode="json")})
        assert not preview.isError
        assert received == []
        submitted = await session.call_tool("submit_job", {"job": spec().model_dump(mode="json")})
        assert not submitted.isError
        assert json.loads(received[0].content)["secrets"] == PUBLIC_SECRETS
        waited = await session.call_tool("wait_job", {"job_id": "job-1", "since": 3, "timeout": 1})
        assert not waited.isError
        assert received[-1].url.params["since"] == "3"
        asset = await session.call_tool("read_asset", {"job_id": "job-1", "asset_id": "proof"})
        assert not asset.isError
        assert "ok=true" in asset.content[0].text
        assert not names["identify_device"].annotations.readOnlyHint
        assert not names["identify_device"].annotations.destructiveHint
        await session.call_tool("identify_device", {"device_id": "mcu-huzzah32"})
        assert received[-1].method == "POST"
        assert received[-1].url.path == "/v1/devices/mcu-huzzah32/identify"
        assert json.loads(received[-1].content) == {"esptool": "auto", "sudo": False}


async def test_http_transport_auth_and_real_mcp_initialize():
    server = create_server(ControllerClient("http://bench", "backend-token"))
    app = http_app(server, "mcp-test-token")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8081",
        ) as client,
    ):
        for verb in ("get", "post", "delete"):
            assert (await getattr(client, verb)("/mcp")).status_code == 401
        client.headers["Authorization"] = "Bearer mcp-test-token"
        async with streamable_http_client("http://127.0.0.1:8081/mcp", http_client=client) as (
            r,
            w,
            _,
        ):
            async with ClientSession(r, w) as session:
                initialized = await session.initialize()
                assert "free4all" in initialized.instructions
                result = await session.call_tool("job_guide")
                assert not result.isError


async def test_stdio_subprocess():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hil_controller.mcp_server"],
        env={**os.environ, "HIL_API_TOKEN": "test-controller-token"},
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        result = await session.initialize()
        assert result.serverInfo.name == "HIL bench"
        assert not (await session.call_tool("list_skills")).isError


async def test_error_body_does_not_leak_or_retry():
    calls = []

    def backend(request):
        calls.append(request)
        return httpx.Response(422, json={"detail": "private-credential"})

    client = ControllerClient("http://bench", "token", transport=httpx.MockTransport(backend))
    with pytest.raises(ValueError, match="HTTP 422") as error:
        await client.request("POST", "/v1/jobs", json={})
    assert "private-credential" not in str(error.value)
    assert len(calls) == 1


async def test_malformed_job_does_not_echo_credentials(caplog):
    server = create_server(ControllerClient("http://bench", "token"))
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(
            "submit_job",
            {
                "job": {
                    "runtime": "invalid",
                    "secrets": {"IO_KEY": "private-value-do-not-echo"},
                }
            },
        )
        assert result.isError
        assert "private-value-do-not-echo" not in result.model_dump_json()
        assert "private-value-do-not-echo" not in caplog.text


async def test_protocol_preserves_external_credentials_only_in_controller_request():
    received = []

    def backend(request):
        received.append(json.loads(request.content))
        return httpx.Response(202, json={"id": "job-2", "summary": "test-private-key"})

    server = create_server(
        ControllerClient(
            "http://bench",
            "controller-token",
            transport=httpx.MockTransport(backend),
        )
    )
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(
            "submit_job",
            {
                "job": {
                    "runtime": "wippersnapper-arduino",
                    "device_id": "dut",
                    "broker": "production",
                    "secrets": {"IO_USERNAME": "account", "IO_KEY": "test-private-key"},
                    "expect_serial": "CLOUD_ASSERTION_OK",
                }
            },
        )
        assert not result.isError
        assert received[0]["secrets"]["IO_KEY"] == "test-private-key"
        assert "test-private-key" not in result.model_dump_json()


async def test_secret_redaction_and_image_download():
    client = ControllerClient(
        "http://bench",
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\nexample",
                headers={"content-type": "application/octet-stream"},
            )
        ),
    )
    client.secret_values.add("short")
    assert client.sanitize({"IO_KEY": "unknown", "msg": "short aio_abcdef"}) == {
        "IO_KEY": "[redacted]",
        "msg": "[redacted] [redacted]",
    }
    assert (await client.asset("/v1/jobs/job/assets/image/download"))[0].type == "image"


async def test_http_guide_and_openapi_include_public_wifi(authed_client):
    response = await authed_client.get("/v1/job-profiles")
    assert response.status_code == 200
    assert response.json()["wifi"]["ssid"] == "free4all"
    schema = (await authed_client.get("/openapi.json")).json()
    assert (
        "password password"
        in schema["components"]["schemas"]["JobRequest"]["properties"]["secrets"]["description"]
    )


def test_http_requires_token():
    with pytest.raises(ValueError, match="HIL_MCP_TOKEN"):
        http_app(create_server(ControllerClient("http://bench", "token")), "")


def test_circuitpython_no_flash_powers_up_before_storage():
    spec = AgentJob(
        runtime="circuitpython",
        device_id="qtpy",
        files={"code.py": "print('ok')"},
        expect_serial="ok",
    )
    stages = [s["type"] for s in build_job(spec)["params"]["stages"]]
    assert stages.index("power_cycle") < stages.index("write_circuitpython")


def test_littlefs_secrets_storage_merges_into_flash_or_writes_alone():
    fw = {"url": "https://example.org/fw.bin"}
    stages = build_job(spec(firmware=fw, secrets_storage="littlefs"))["params"]["stages"]
    types = [s["type"] for s in stages]
    assert "write_secrets_msc" not in types
    assert next(s for s in stages if s["type"] == "flash")["littlefs_secrets"] is True
    assert types[-1] == "verify_checkin"
    bare = build_job(spec(secrets_storage="littlefs"))["params"]["stages"]
    assert [s["type"] for s in bare] == [
        "enter_bootloader", "write_secrets_littlefs", "power_cycle", "verify_checkin",
    ]
    cloud = build_job(
        spec(
            firmware=fw, secrets_storage="littlefs", broker="production", expect_serial="ok",
            secrets={"IO_USERNAME": "account", "IO_KEY": "live-test-example"},
        )
    )["params"]["stages"]
    flash = next(s for s in cloud if s["type"] == "flash")
    assert flash["io_url"] == "io.adafruit.com"


def test_secrets_storage_defaults_to_auto_and_leaves_the_choice_to_the_bench():
    fw = {"url": "https://example.org/fw.bin"}
    job = build_job(spec(firmware=fw))
    assert job["params"]["secrets_storage"] == "auto"
    assert "write_secrets_msc" in [s["type"] for s in job["params"]["stages"]]
    pinned = build_job(spec(firmware=fw, secrets_storage="msc"))
    assert pinned["params"]["secrets_storage"] == "msc"


# --------------------------------------------------------------------------- #
# A-1: device-aware default flash stages in build_job / prepare_job / submit_job
# --------------------------------------------------------------------------- #
FW = {"url": "https://example.org/fw.uf2"}
PICO_W = {"id": "mcu-pico-w-hil006", "model": "Raspberry Pi Pico W", "flasher": None,
          "build_target": None, "usb": {"vid": "2e8a", "pid": "f00a"}}
PYPORTAL = {"id": "mcu-pyportal", "model": "PyPortal M4 Titano", "flasher": "uf2-msc",
            "build_target": "adafruit_pyportal_m4_titano"}
HUZZAH32 = {"id": "mcu-huzzah32", "model": "HUZZAH32 ESP32 Feather", "flasher": "esptool",
            "usb": {"vid": "10c4", "pid": "ea60"}}
SECRETS_TAIL = ["write_secrets_msc", "power_cycle", "verify_checkin"]


def _types(request: dict) -> list[str]:
    return [s["type"] for s in request["params"]["stages"]]


@pytest.mark.parametrize(
    ("device", "flash"),
    [
        (PICO_W, ["enter_bootsel", "picotool_rescue", "power_cycle"]),
        (PYPORTAL, ["enter_bootloader", "erase", "flash", "power_cycle"]),
        (HUZZAH32, ["enter_bootloader", "erase", "flash", "verify", "power_cycle"]),
        (None, ["enter_bootloader", "erase", "flash", "verify", "power_cycle"]),
    ],
)
def test_build_job_picks_the_flash_cycle_for_the_device(device, flash) -> None:
    request = build_job(spec(firmware=FW, device_id=(device or {}).get("id", "dut")), device)
    assert _types(request) == flash + SECRETS_TAIL
    if device is PICO_W:
        load = request["params"]["stages"][1]
        assert (load["action"], load["require_port"]) == ("load", False)
    if device is PYPORTAL:
        assert request["params"]["stages"][2]["flasher"] == "uf2-msc"


def test_build_job_explicit_stages_win_over_the_device() -> None:
    stages = [{"type": "power_cycle"}]
    request = build_job(spec(firmware=FW, params={"stages": stages}), PICO_W)
    assert request["params"]["stages"] == stages


def _device_backend(received: list, records: dict):
    def backend(request):
        received.append(request)
        if request.method == "GET" and request.url.path.startswith("/v1/devices/"):
            dev_id = request.url.path.rsplit("/", 1)[1]
            if dev_id in records:
                return httpx.Response(200, json=records[dev_id])
            return httpx.Response(404, json={"detail": "no such device"})
        return httpx.Response(202, json={"id": "job-1"})
    return backend


async def test_prepare_and_submit_use_the_device_record() -> None:
    received: list = []
    server = create_server(ControllerClient(
        "http://bench", "token",
        transport=httpx.MockTransport(_device_backend(received, {PICO_W["id"]: PICO_W})),
    ))
    job = spec(firmware=FW, device_id=PICO_W["id"]).model_dump(mode="json")
    async with create_connected_server_and_client_session(server) as session:
        preview = await session.call_tool("prepare_job", {"job": job})
        assert not preview.isError
        body = json.loads(preview.content[0].text)
        assert _types(body["request"])[:3] == ["enter_bootsel", "picotool_rescue", "power_cycle"]
        assert "device_note" not in body
        assert [r.method for r in received] == ["GET"]  # read-only: no job posted
        submitted = await session.call_tool("submit_job", {"job": job})
        assert not submitted.isError
    assert [(r.method, r.url.path) for r in received] == [
        ("GET", "/v1/devices/mcu-pico-w-hil006"),
        ("GET", "/v1/devices/mcu-pico-w-hil006"),
        ("POST", "/v1/jobs"),
    ]
    posted = json.loads(received[-1].content)
    assert _types(posted) == ["enter_bootsel", "picotool_rescue", "power_cycle", *SECRETS_TAIL]


async def test_prepare_job_falls_back_with_a_note_when_the_record_is_missing() -> None:
    received: list = []
    server = create_server(ControllerClient(
        "http://bench", "token", transport=httpx.MockTransport(_device_backend(received, {})),
    ))
    job = spec(firmware=FW, device_id="mcu-unknown").model_dump(mode="json")
    async with create_connected_server_and_client_session(server) as session:
        preview = await session.call_tool("prepare_job", {"job": job})
    body = json.loads(preview.content[0].text)
    assert _types(body["request"])[0] == "enter_bootloader"
    assert "mcu-unknown record unavailable" in body["device_note"]


async def test_no_device_lookup_without_firmware_or_with_stages() -> None:
    received: list = []
    server = create_server(ControllerClient(
        "http://bench", "token",
        transport=httpx.MockTransport(_device_backend(received, {PICO_W["id"]: PICO_W})),
    ))
    async with create_connected_server_and_client_session(server) as session:
        for job in (
            spec(device_id=PICO_W["id"]),
            spec(firmware=FW, device_id=PICO_W["id"], params={"stages": [{"type": "power_cycle"}]}),
        ):
            await session.call_tool("prepare_job", {"job": job.model_dump(mode="json")})
    assert received == []



async def test_prepare_job_through_the_real_device_endpoint(tmp_path) -> None:
    """A-1 acceptance through the real GET /v1/devices/{id} (not a hand-made dict)."""
    from hil_controller.main import create_app

    topo = tmp_path / "t.yaml"
    topo.write_text(
        "hosts:\n"
        "  - id: rpi-hil006\n    addr: 127.0.0.10\n    transport: fake\n"
        "devices:\n"
        "  - id: mcu-pyportal\n    host_id: rpi-hil006\n    kind: microcontroller\n"
        "    model: \"PyPortal M4 Titano\"\n    flasher: uf2-msc\n"
        "    build_target: adafruit_pyportal_m4_titano\n"
        "  - id: mcu-pico-w-hil006\n    host_id: rpi-hil006\n    kind: microcontroller\n"
        "    model: \"Raspberry Pi Pico W\"\n    usb: { vid: \"2e8a\", pid: \"f00a\" }\n"
        "  - id: mcu-huzzah32\n    host_id: rpi-hil006\n    kind: microcontroller\n"
        "    model: \"HUZZAH32 ESP32 Feather\"\n    flasher: esptool\n"
    )
    db_file = str(tmp_path / "a1.db")
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file, topology_file=str(topo))
    async with app.router.lifespan_context(app):
        server = create_server(ControllerClient(
            "http://test", "test-token-for-ci", transport=httpx.ASGITransport(app=app)
        ))
        async with create_connected_server_and_client_session(server) as session:
            got = {}
            for dev in ("mcu-pyportal", "mcu-pico-w-hil006", "mcu-huzzah32"):
                job = spec(firmware=FW, device_id=dev).model_dump(mode="json")
                res = await session.call_tool("prepare_job", {"job": job})
                assert not res.isError, res.content
                body = json.loads(res.content[0].text)
                assert "device_note" not in body
                got[dev] = _types(body["request"])
    assert got["mcu-pyportal"] == ["enter_bootloader", "erase", "flash", "power_cycle",
                                   *SECRETS_TAIL]
    assert got["mcu-pico-w-hil006"] == ["enter_bootsel", "picotool_rescue", "power_cycle",
                                        *SECRETS_TAIL]
    assert got["mcu-huzzah32"] == ["enter_bootloader", "erase", "flash", "verify",
                                   "power_cycle", *SECRETS_TAIL]
