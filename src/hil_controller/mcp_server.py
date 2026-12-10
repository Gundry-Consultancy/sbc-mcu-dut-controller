"""Vendor-neutral MCP facade for the HIL controller (stdio or Streamable HTTP)."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock, ImageContent, TextContent, ToolAnnotations
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from hil_controller.job_profiles import WIFI_HELP, AgentJob, build_job, job_guide

INSTRUCTIONS = (
    "Run HIL jobs through the existing controller. First call job_guide and list_targets; "
    "read hil-job-api and the relevant current skill before preparing a job. " + WIFI_HELP + " "
    "Production io.adafruit.com, staging io.adafruit.us, and dev-lan require explicitly supplied "
    "IO_USERNAME/IO_KEY. Never request personal credentials for a protoMQ job. "
    "prepare_job previews without running hardware; submit_job acquires hardware and may flash it. "
    "Pass next_since to wait_job; inspect result and proof assets, not just finished state. "
    "Skills are read on demand so updates appear without server restart."
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
MUTATING = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)
#: Reads hardware without writing it, but may reset a running board.
IDENTIFY = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
)


class ControllerClient:
    """Fixed-origin HTTP client; no automatic retries for job submissions."""

    def __init__(
        self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        url = httpx.URL(base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "HIL_API_BASE must be an HTTP(S) controller URL without credentials/query"
            )
        if not token:
            raise ValueError("HIL_API_TOKEN is required (no-secrets refers to DUT credentials)")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.secret_values: set[str] = {token}

    def sanitize(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: (
                    "[redacted]"
                    if re.search(r"key|password|token|secret|authorization|pat$", k, re.I)
                    else self.sanitize(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.sanitize(v) for v in value]
        if isinstance(value, str):
            for secret in sorted(self.secret_values, key=len, reverse=True):
                if secret:
                    value = value.replace(secret, "[redacted]")
            return re.sub(r"aio_[A-Za-z0-9_-]+", "[redacted]", value)
        return value

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=65,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                response = await client.request(method, path, **kwargs)
                response.raise_for_status()
                return self.sanitize(response.json())
        except httpx.HTTPStatusError as exc:
            # Validation bodies can echo submitted credentials. Do not relay them.
            raise ValueError(
                f"Controller returned HTTP {exc.response.status_code}; "
                "check access, target, and job schema"
            ) from None
        except (httpx.RequestError, ValueError):
            raise ValueError(
                "Controller response unavailable. Submission may have succeeded; "
                "check controller jobs before resubmitting."
            ) from None

    async def asset(self, path: str) -> list[TextContent | ImageContent]:
        try:
            async with (
                httpx.AsyncClient(
                    base_url=self.base_url,
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=30,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client,
                client.stream("GET", path) as response,
            ):
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 2 * 1024 * 1024:
                        raise ValueError("Asset exceeds 2 MiB; use the authenticated HTTP download")
                mime = response.headers.get("content-type", "").split(";")[0]
                # The existing asset API uses octet-stream for camera artifacts.
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    mime = "image/png"
                elif data.startswith(b"\xff\xd8\xff"):
                    mime = "image/jpeg"
                elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    mime = "image/webp"
                if mime in {"image/png", "image/jpeg", "image/webp"}:
                    return [
                        ImageContent(
                            type="image", data=base64.b64encode(data).decode(), mimeType=mime
                        )
                    ]
                if mime.startswith("text/") or mime in {"application/json", ""}:
                    return [
                        TextContent(
                            type="text", text=self.sanitize(data.decode("utf-8", "replace"))
                        )
                    ]
                raise ValueError("Binary artifact: use the authenticated HTTP download")
        except (httpx.RequestError, httpx.HTTPStatusError):
            raise ValueError(
                "Asset unavailable; check controller access and job/asset IDs"
            ) from None


class SkillStore:
    """Canonical skills read afresh, with hashes for detecting upcoming updates."""

    def __init__(self, root: Path | None = None):
        checkout = Path(__file__).resolve().parents[2] / ".agent" / "skills"
        bundled = Path(__file__).parent / "agent_skills"
        self.root = (root or (checkout if checkout.is_dir() else bundled)).resolve()

    def catalog(self) -> list[dict[str, str]]:
        return [
            {"name": p.parent.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
            for p in sorted(self.root.glob("*/SKILL.md"))
            if p.resolve().is_relative_to(self.root)
        ]

    def read(self, name: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise ValueError("Choose a skill name from list_skills")
        path = (self.root / name / "SKILL.md").resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError("Skill is unavailable; call list_skills again")
        return path.read_text(encoding="utf-8")


def _segment(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid controller identifier")
    return quote(value, safe="")


class HilMCP(FastMCP):
    """Validate credential-bearing arguments before SDK error/log formatting."""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if name in {"prepare_job", "submit_job"}:
            try:
                job = AgentJob.model_validate(arguments.get("job"))
            except ValidationError:
                raise ValueError(
                    "Invalid job arguments; consult job_guide request_schema. " + WIFI_HELP
                ) from None
            # Retain SecretStr wrappers for subsequent SDK validation/log formatting.
            arguments = {"job": job}
        return await super().call_tool(name, arguments)


#: Largest decoded chunk for ``upload_firmware_chunk`` and largest assembled image.
FIRMWARE_CHUNK_MAX = 2 * 1024 * 1024
FIRMWARE_UPLOAD_MAX = 32 * 1024 * 1024
#: An unfinished chunked upload is dropped after this many seconds.
FIRMWARE_UPLOAD_TTL_S = 1800
#: Unfinished chunked uploads held at once, and the bytes they may hold in
#: total (they live in this process's memory until the final chunk).
FIRMWARE_UPLOADS_MAX = 4
FIRMWARE_UPLOADS_TOTAL_MAX = 64 * 1024 * 1024
_FIRMWARE_NAME = re.compile(r"[A-Za-z0-9_.-]+\.(bin|uf2|hex)")
_UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def create_server(
    client: ControllerClient,
    skills: SkillStore | None = None,
    allowed_hosts: list[str] | None = None,
    *,
    local_files: bool = False,
) -> FastMCP:
    """*local_files* registers ``upload_firmware_file`` (read a path on the
    machine running this MCP server). Only the stdio transport turns it on:
    there the server runs on the agent's own machine; over HTTP it would read
    files on the controller."""
    store = skills or SkillStore()
    uploads: dict[str, dict[str, Any]] = {}
    server = HilMCP(
        "HIL bench",
        instructions=INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *(allowed_hosts or [])],
        ),
    )

    @server.tool(name="job_guide", annotations=READ_ONLY)
    def guide() -> dict[str, Any]:
        """Recipes and secrets help. Public Wi-Fi: free4all / password; no personal IO needed."""
        return {**job_guide(), "request_schema": AgentJob.model_json_schema()}

    @server.tool(annotations=READ_ONLY)
    def list_skills() -> list[dict[str, str]]:
        """List the current canonical skills and content hashes; re-read after an update."""
        return store.catalog()

    @server.tool(annotations=READ_ONLY)
    def read_skill(name: str) -> str:
        """Read a live canonical job skill. Start with hil-job-api."""
        return store.read(name)

    @server.resource("hil://skills/{name}")
    def skill_resource(name: str) -> str:
        return store.read(name)

    @server.resource("hil://job-guide")
    def guide_resource() -> str:
        return json.dumps(job_guide())

    @server.tool(annotations=READ_ONLY)
    async def list_targets() -> Any:
        """Discover live bench targets, including unavailable devices and reasons."""
        return await client.request("GET", "/v1/targets")

    async def device_for(job: AgentJob) -> tuple[dict[str, Any] | None, str | None]:
        """The target's device record when its flash cycle depends on it.

        Only fetched for a firmware job on an explicit device with no
        ``params.stages`` (otherwise the record changes nothing). A failed
        lookup falls back to ``None`` (the ESP32 esptool cycle) with a note.
        """
        if not job.firmware or not job.device_id or "stages" in job.params:
            return None, None
        try:
            record = await client.request("GET", f"/v1/devices/{quote(job.device_id, safe='')}")
        except Exception as exc:  # noqa: BLE001 - preview/submit still work, with a note
            return None, (
                f"device {job.device_id} record unavailable ({type(exc).__name__}); "
                "the ESP32 esptool flash cycle was used. Pass params.stages to choose."
            )
        return (record if isinstance(record, dict) else None), None

    @server.tool(annotations=READ_ONLY)
    async def prepare_job(job: AgentJob) -> dict[str, Any]:
        """Preview a job without hardware changes; secret values are omitted.

        With firmware and no params.stages, the flash cycle shown is the one
        the target device uses (read from its device record).
        """
        client.secret_values.update(v.get_secret_value() for v in job.secrets.values())
        device, note = await device_for(job)
        request = build_job(job, device)
        request["secrets"] = {
            k: "[supplied]" if k in job.secrets else "[public test default]"
            for k in request["secrets"]
        }
        out: dict[str, Any] = {
            "request": client.sanitize(request),
            "wifi_help": WIFI_HELP,
            "next": "Call submit_job with the original AgentJob, not this redacted preview.",
        }
        if note:
            out["device_note"] = note
        return out

    @server.tool(annotations=MUTATING)
    async def submit_job(job: AgentJob) -> Any:
        """Run on real hardware; may flash/reset the selected DUT."""
        device, note = await device_for(job)
        if note:
            logging.getLogger(__name__).warning("submit_job: %s", note)
        request = build_job(job, device)
        client.secret_values.update(v.get_secret_value() for v in job.secrets.values())
        return await client.request("POST", "/v1/jobs", json=request)

    @server.tool(annotations=READ_ONLY)
    def proto_send_stage(
        message_type: str | None = None,
        payload: dict[str, Any] | None = None,
        display_action: Literal["add", "write", "modify", "remove"] | None = None,
        display: dict[str, Any] | None = None,
        proto: str | None = None,
        api: Literal["v1", "v2"] | None = None,
        protobuf_ref: str | None = None,
        echo: bool | dict[str, Any] = False,
        settle_s: float = 0.0,
    ) -> dict[str, Any]:
        """Build an inject_protobuf stage to add to submit_job params.stages (no hardware).

        Generic send: message_type (e.g. ws.display.B2D, ws.i2c.B2D,
        wippersnapper.signal.v1.DisplayRequest) + payload (camelCase or snake_case
        JSON); the job's protoMQ validates and wraps it. Display: display_action
        add/write/modify/remove + display params (display_class tft/epd/oled/
        char_lcd/led_backpack, name, driver, spi{pin_sck,...} or i2c{pin_scl,
        pin_sda,address}, width/height/...); proto alpha.6 (default), alpha.5 or
        v1. echo=true records the broker's decoded view and device replies.
        Merge the returned params (protobuf_ref pin) into the job params.
        """
        from hil_controller.adapters.proto_send import build_send_stage

        return build_send_stage(
            message_type=message_type, payload=payload, display_action=display_action,
            display=display, proto=proto, api=api, protobuf_ref=protobuf_ref, echo=echo,
            settle_s=settle_s,
        )

    @server.tool(annotations=IDENTIFY)
    async def identify_device(
        device_id: str, esptool: Literal["auto", "always", "never"] = "auto", sudo: bool = False
    ) -> Any:
        """Read chip type + factory MAC of the board on a device's port and compare with
        its record (for surveys). Writes nothing, but a UART-bridge board's app restarts
        (esptool reset); USB-Serial/JTAG boards are read from their USB serial with no
        reset; boards with an unknown USB mode are refused. Refused while a job holds the
        device. sudo: run esptool under sudo, as a job's params.sudo. Returns
        record_with: the PATCH /v1/devices body that would record an unrecorded MAC."""
        return await client.request(
            "POST",
            f"/v1/devices/{_segment(device_id)}/identify",
            json={"esptool": esptool, "sudo": sudo},
        )

    @server.tool(annotations=MUTATING)
    async def upload_firmware(filename: str, content_base64: str) -> Any:
        """Upload up to 2 MiB in one call; larger images: upload_firmware_chunk,
        upload_firmware_file (stdio), the HTTP upload API, or params.firmware
        url / artifact."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(bin|uf2|hex)", filename):
            raise ValueError("Use a simple .bin, .uf2, or .hex filename")
        if len(content_base64) > 2796204:
            raise ValueError("Firmware exceeds the 2 MiB MCP upload limit")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("Firmware content must be valid base64") from None
        if not content or len(content) > 2 * 1024 * 1024:
            raise ValueError("Firmware must be nonempty and at most 2 MiB")
        return await client.request(
            "POST",
            "/v1/firmware",
            params={"filename": filename},
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )

    async def post_firmware(filename: str, content: bytes) -> Any:
        return await client.request(
            "POST",
            "/v1/firmware",
            params={"filename": filename},
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )

    def check_digest(content: bytes, sha256: str | None) -> None:
        if sha256 and hashlib.sha256(content).hexdigest() != sha256.strip().lower():
            raise ValueError("sha256 of the assembled firmware does not match")

    @server.tool(annotations=MUTATING)
    async def upload_firmware_chunk(
        upload_id: str,
        index: int,
        content_base64: str,
        final: bool = False,
        filename: str = "firmware.bin",
        sha256: str | None = None,
    ) -> Any:
        """Upload firmware of any size up to 32 MiB in base64 chunks of at most 2 MiB.

        Send chunks in order with index 0, 1, 2 ... under one upload_id of your
        choosing ([A-Za-z0-9_-]); set final=true on the last one (with filename,
        and optionally sha256 of the whole image). The last call stores the image
        and returns {path, sha256, ...}: pass path as params.firmware.path.
        """
        now = time.monotonic()
        for key in [k for k, v in uploads.items() if now - v["t"] > FIRMWARE_UPLOAD_TTL_S]:
            uploads.pop(key, None)
        if not _UPLOAD_ID.fullmatch(upload_id):
            raise ValueError("upload_id must be 1-64 characters of [A-Za-z0-9_-]")
        if final and not _FIRMWARE_NAME.fullmatch(filename):
            raise ValueError("Use a simple .bin, .uf2, or .hex filename")
        state = uploads.get(upload_id)
        expected = len(state["parts"]) if state else 0
        if index != expected:
            raise ValueError(f"chunk {index} out of order; expected index {expected}")
        if state is None and len(uploads) >= FIRMWARE_UPLOADS_MAX:
            raise ValueError(
                f"{FIRMWARE_UPLOADS_MAX} chunked uploads are already in progress; "
                "finish one (or wait for it to expire) first"
            )
        try:
            chunk = base64.b64decode(content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("Chunk content must be valid base64") from None
        if not chunk or len(chunk) > FIRMWARE_CHUNK_MAX:
            raise ValueError("Each chunk must be nonempty and at most 2 MiB")
        if state is not None and state["size"] + len(chunk) > FIRMWARE_UPLOAD_MAX:
            uploads.pop(upload_id, None)
            raise ValueError("Firmware exceeds the 32 MiB chunked upload limit")
        held = sum(v["size"] for v in uploads.values())
        if held + len(chunk) > FIRMWARE_UPLOADS_TOTAL_MAX:
            raise ValueError(
                "Too much unfinished chunked upload data is held on this server; "
                "finish or abandon other uploads first"
            )
        if state is None:
            state = uploads[upload_id] = {"parts": [], "size": 0, "t": now}
        state["parts"].append(chunk)
        state["size"] += len(chunk)
        state["t"] = now
        if not final:
            return {"upload_id": upload_id, "received": index + 1, "bytes": state["size"]}
        content = b"".join(uploads.pop(upload_id)["parts"])
        check_digest(content, sha256)
        return await post_firmware(filename, content)

    if local_files:

        @server.tool(annotations=MUTATING)
        async def upload_firmware_file(
            path: str, filename: str | None = None, sha256: str | None = None
        ) -> Any:
            """Upload a firmware file (.bin/.uf2/.hex, up to 32 MiB) from this machine.

            Returns {path, sha256, ...}: pass path as params.firmware.path. Only
            offered by a stdio MCP server, which runs on your own machine.
            """
            src = Path(path).expanduser()
            if src.suffix.lower() not in (".bin", ".uf2", ".hex"):
                raise ValueError("Only a .bin, .uf2 or .hex file can be uploaded")
            name = filename or src.name
            if not _FIRMWARE_NAME.fullmatch(name):
                raise ValueError("Use a simple .bin, .uf2, or .hex filename")
            if not src.is_file():
                raise ValueError(f"No such file: {src}")
            size = src.stat().st_size
            if not size or size > FIRMWARE_UPLOAD_MAX:
                raise ValueError("Firmware must be nonempty and at most 32 MiB")
            content = src.read_bytes()
            check_digest(content, sha256)
            return await post_firmware(name, content)

    @server.tool(annotations=READ_ONLY)
    async def get_job(job_id: str) -> Any:
        """Read job state and result; finished alone does not establish test success."""
        return await client.request("GET", f"/v1/jobs/{_segment(job_id)}")

    @server.tool(annotations=READ_ONLY)
    async def wait_job(job_id: str, since: int = 0, timeout: int = 10) -> Any:
        """Poll once (1–30s). Reuse next_since; stop on terminal state and inspect result."""
        if since < 0 or not 1 <= timeout <= 30:
            raise ValueError("since must be nonnegative; timeout must be 1–30 seconds")
        return await client.request(
            "GET", f"/v1/jobs/{_segment(job_id)}/wait", params={"since": since, "timeout": timeout}
        )

    @server.tool(annotations=READ_ONLY)
    async def list_assets(job_id: str) -> Any:
        """List job proof artifacts. Download URLs require the controller bearer token."""
        return await client.request("GET", f"/v1/jobs/{_segment(job_id)}/assets")

    @server.tool(annotations=READ_ONLY)
    async def read_asset(job_id: str, asset_id: str) -> list[TextContent | ImageContent]:
        """Read a proof log or camera image (up to 2 MiB) with controller authentication."""
        return await client.asset(
            f"/v1/jobs/{_segment(job_id)}/assets/{_segment(asset_id)}/download"
        )

    @server.tool(annotations=MUTATING)
    async def power_up_host(host_id: str) -> Any:
        """Power a bench host's USB tree up and verify it, e.g. after a manual reboot.

        Runs the host's power-up routine (ON presses only in cascade mode; hub-feed
        channels and protected USB paths are never switched) and reports whether
        every expected hub enumerated (`ok`, `missing_hubs`). Refused while jobs
        run on the host. Clears a host's wedge flag when the tree comes up whole.
        """
        return await client.request(
            "POST", f"/v1/hosts/{_segment(host_id)}/power-up", timeout=300
        )

    @server.tool(annotations=MUTATING)
    async def cancel_job(job_id: str) -> Any:
        """Cancel this job and let the controller release its hardware lease."""
        return await client.request("POST", f"/v1/jobs/{_segment(job_id)}/cancel")

    @server.tool(annotations=READ_ONLY)
    async def device_power_status(device_id: str) -> Any:
        """Read a DUT's power backend and state (Smart USB Hub port read-back,
        bridge port power, or solenoid channel). Switches nothing."""
        return await client.request("GET", f"/v1/devices/{_segment(device_id)}/power")

    @server.tool(annotations=MUTATING)
    async def device_power(
        device_id: str,
        action: Literal["on", "off", "cycle"],
        off_s: float = 2.0,
        force: bool = False,
    ) -> Any:
        """Switch ONE DUT's own power port on/off or power-cycle it (audited).

        Refused while a job holds the device unless force=true. Never a bulk
        switch; a Smart USB Hub's controller port is never reachable.
        """
        if not 0 <= off_s <= 30:
            raise ValueError("off_s must be 0-30 seconds")
        return await client.request(
            "POST",
            f"/v1/devices/{_segment(device_id)}/power",
            json={"action": action, "off_s": off_s, "force": force},
        )

    @server.tool(annotations=READ_ONLY)
    async def host_power_hubs(host_id: str) -> Any:
        """Read-only status of the Smart USB Hubs powering a host's DUTs, incl.
        each port's start-up power_mode (never written by the controller)."""
        return await client.request("GET", f"/v1/hosts/{_segment(host_id)}/power-hubs")

    return server


class BearerMiddleware:
    """Authenticate every remote MCP request before handing it to the SDK."""

    def __init__(self, app: ASGIApp, token: str):
        if not token:
            raise ValueError("HIL_MCP_TOKEN is required for Streamable HTTP")
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            authorization = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(authorization, self.expected):
                await JSONResponse(
                    {"error": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)


def http_app(server: FastMCP, token: str) -> Starlette:
    app = server.streamable_http_app()
    if not token:
        raise ValueError("HIL_MCP_TOKEN is required for Streamable HTTP")
    app.add_middleware(BearerMiddleware, token=token)
    return app


def cli() -> None:
    parser = argparse.ArgumentParser(description=INSTRUCTIONS)
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)  # stderr, never the stdio protocol stream
    client = ControllerClient(
        os.environ.get("HIL_API_BASE", "http://127.0.0.1:8080"), os.environ.get("HIL_API_TOKEN", "")
    )
    root = os.environ.get("HIL_SKILLS_DIR")
    hosts = [h.strip() for h in os.environ.get("HIL_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    server = create_server(
        client,
        SkillStore(Path(root) if root else None),
        allowed_hosts=hosts,
        local_files=args.transport == "stdio",
    )
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        import uvicorn

        uvicorn.run(
            http_app(server, os.environ.get("HIL_MCP_TOKEN", "")),
            host=args.host,
            port=args.port,
            log_level="warning",
        )


if __name__ == "__main__":
    cli()
