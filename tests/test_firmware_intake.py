"""Firmware intake for agents and CI (A-5, issue #28).

- MCP ``upload_firmware_chunk``: images over the 2 MiB single-call limit (a
  3.2 MB ESP32-S3 combined.bin) in ordered base64 chunks;
- MCP ``upload_firmware_file``: a local path, stdio transport only;
- ``params.firmware.artifact {repo, run_id, name}``: the controller looks the
  GitHub Actions artifact up and extracts the member, byte-identical to CI's.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from hil_controller.adapters import firmware_fetch as ff

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from hil_controller.mcp_server import ControllerClient, create_server  # noqa: E402

IMAGE = bytes(range(256)) * 12500  # 3.2 MB, like an ESP32-S3 combined.bin
IMAGE_SHA = hashlib.sha256(IMAGE).hexdigest()


def _server(received: list, *, local_files: bool = False):
    def backend(request):
        received.append(request)
        body = request.content
        return httpx.Response(200, json={
            "path": "/srv/firmware_uploads/x-" + request.url.params["filename"],
            "size_bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
        })
    return create_server(
        ControllerClient("http://bench", "token", transport=httpx.MockTransport(backend)),
        local_files=local_files,
    )


def _chunks(data: bytes, size: int = 2 * 1024 * 1024) -> list[str]:
    return [base64.b64encode(data[i:i + size]).decode() for i in range(0, len(data), size)]


async def test_chunked_upload_reaches_the_controller_intact() -> None:
    received: list = []
    async with create_connected_server_and_client_session(_server(received)) as session:
        parts = _chunks(IMAGE)
        assert len(parts) == 2
        r0 = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "s3-build", "index": 0, "content_base64": parts[0]})
        assert not r0.isError and json.loads(r0.content[0].text)["received"] == 1
        assert received == []  # nothing posted until the final chunk
        r1 = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "s3-build", "index": 1, "content_base64": parts[1], "final": True,
            "filename": "combined.bin", "sha256": IMAGE_SHA})
        assert not r1.isError, r1.content
    assert len(received) == 1
    assert received[0].url.path == "/v1/firmware"
    assert received[0].url.params["filename"] == "combined.bin"
    assert received[0].content == IMAGE
    assert json.loads(r1.content[0].text)["sha256"] == IMAGE_SHA


async def test_chunked_upload_refuses_out_of_order_and_bad_digest() -> None:
    received: list = []
    async with create_connected_server_and_client_session(_server(received)) as session:
        parts = _chunks(IMAGE)
        bad = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "u", "index": 1, "content_base64": parts[1]})
        assert bad.isError and "expected index 0" in bad.content[0].text
        await session.call_tool("upload_firmware_chunk", {
            "upload_id": "u", "index": 0, "content_base64": parts[0]})
        wrong = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "u", "index": 1, "content_base64": parts[1], "final": True,
            "filename": "combined.bin", "sha256": "0" * 64})
        assert wrong.isError and "sha256" in wrong.content[0].text
        big = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "v", "index": 0,
            "content_base64": base64.b64encode(b"x" * (2 * 1024 * 1024 + 1)).decode()})
        assert big.isError and "at most 2 MiB" in big.content[0].text
    assert received == []


async def test_file_upload_only_on_stdio(tmp_path: Path) -> None:
    fw = tmp_path / "combined.bin"
    fw.write_bytes(IMAGE)
    received: list = []
    async with create_connected_server_and_client_session(_server(received)) as session:
        names = {t.name for t in (await session.list_tools()).tools}
        assert "upload_firmware_file" not in names and "upload_firmware_chunk" in names
    async with create_connected_server_and_client_session(
        _server(received, local_files=True)
    ) as session:
        r = await session.call_tool("upload_firmware_file", {"path": str(fw), "sha256": IMAGE_SHA})
        assert not r.isError, r.content
        missing = await session.call_tool("upload_firmware_file", {"path": str(tmp_path / "x.bin")})
        assert missing.isError
    assert len(received) == 1 and received[0].content == IMAGE


# --------------------------------------------------------------------------- #
# params.firmware.artifact
# --------------------------------------------------------------------------- #
ART = {"repo": "adafruit/Adafruit_Wippersnapper_Arduino", "run_id": 123456, "name": "build-esp32s3"}
LIST_URL = (
    "https://api.github.com/repos/adafruit/Adafruit_Wippersnapper_Arduino/"
    "actions/runs/123456/artifacts"
)
ZIP_URL = "https://api.github.com/repos/adafruit/Adafruit_Wippersnapper_Arduino/actions/artifacts/9/zip"


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ("x", "must be an object"),
        ({**ART, "repo": "no-slash"}, "repo must be 'owner/name'"),
        ({**ART, "run_id": 0}, "run_id must be a positive integer"),
        ({**ART, "run_id": True}, "run_id must be a positive integer"),
        ({**ART, "name": ""}, "name is required"),
        ({**ART, "glob": "*.bin"}, "unknown key"),
    ],
)
def test_artifact_spec_validation(spec, match: str) -> None:
    with pytest.raises(ff.FirmwareFetchError, match=match):
        ff.validate_artifact_spec(spec)
    assert ff.validate_artifact_spec({**ART, "run_id": "123456"})["run_id"] == 123456


@respx.mock
async def test_artifact_firmware_is_the_bytes_ci_built(tmp_path: Path) -> None:
    lookup = respx.get(LIST_URL).mock(return_value=httpx.Response(200, json={"artifacts": [
        {"name": "build-esp32s3", "expired": True, "archive_download_url": ZIP_URL + "-old"},
        {"name": "build-esp32s3", "expired": False, "archive_download_url": ZIP_URL},
    ]}))
    respx.get(ZIP_URL).mock(return_value=httpx.Response(200, content=_zip({
        "wippersnapper.qtpy_esp32s3.combined.bin": IMAGE, "README.txt": b"x"})))
    lines: list[str] = []
    out = await ff.resolve_firmware_local(
        {"artifact": ART, "sha256": IMAGE_SHA}, dest_dir=tmp_path, token="ghs_test",
        on_line=lines.append,
    )
    assert hashlib.sha256(Path(out).read_bytes()).hexdigest() == IMAGE_SHA
    req = lookup.calls[0].request
    assert req.headers["authorization"] == "Bearer ghs_test"
    assert req.url.params["name"] == "build-esp32s3"
    assert any("looking up artifact 'build-esp32s3'" in ln for ln in lines)


@respx.mock
async def test_artifact_errors_are_clear(tmp_path: Path) -> None:
    with pytest.raises(ff.FirmwareFetchError, match="needs a GitHub token"):
        await ff.resolve_firmware_local({"artifact": ART}, dest_dir=tmp_path, token=None)
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, json={"artifacts": []}))
    with pytest.raises(ff.FirmwareFetchError, match="no artifact named 'build-esp32s3'"):
        await ff.resolve_firmware_local({"artifact": ART}, dest_dir=tmp_path, token="t")


async def test_submit_rejects_a_malformed_artifact(authed_client) -> None:
    body = {
        "target": {"device": {"id": "dut"}, "pool": "public"},
        "script": "firmware-bench",
        "params": {"firmware": {"artifact": {"repo": "x", "run_id": 1, "name": "n"}}},
    }
    r = await authed_client.post("/v1/jobs", json=body)
    assert r.status_code == 422
    assert "artifact.repo" in r.text


async def test_firmware_bench_resolves_an_artifact(tmp_path: Path, monkeypatch) -> None:
    """firmware-bench hands params.firmware.artifact to resolve_firmware_local."""
    from pathlib import PurePosixPath
    from unittest.mock import AsyncMock

    from tests.test_firmware_bench import _adapter

    seen: list[dict] = []
    fetched = tmp_path / "fetched.bin"
    fetched.write_bytes(IMAGE)

    async def fake_resolve(fw, **kw):
        seen.append(dict(fw))
        return str(fetched)

    monkeypatch.setattr(ff, "resolve_firmware_local", fake_resolve)
    monkeypatch.setenv("HIL_FIRMWARE_FETCH_TOKEN", "ghs_test")
    a = _adapter(tmp_path, firmware={"artifact": ART, "member": "*combined.bin"})
    a.bind_runtime(emit=AsyncMock(), db_path=None, job_id="job-1")
    remote = await a._stage_firmware(PurePosixPath("/tmp/hil/job-1"))
    assert seen and seen[0]["artifact"] == ART
    assert str(remote).endswith("firmware.bin")


# --------------------------------------------------------------------------- #
# Review fixes: token scope, repo allowlist, upload caps
# --------------------------------------------------------------------------- #
@respx.mock
async def test_fetch_token_is_never_sent_to_a_non_github_host(tmp_path: Path) -> None:
    route = respx.get("https://evil.example/fw.bin").mock(
        return_value=httpx.Response(200, content=IMAGE))
    lines: list[str] = []
    await ff.resolve_firmware_local(
        {"url": "https://evil.example/fw.bin"}, dest_dir=tmp_path, token="ghs_secret",
        on_line=lines.append,
    )
    assert "authorization" not in route.calls[0].request.headers
    assert any("token=no" in ln for ln in lines)


@respx.mock
async def test_fetch_token_only_for_allowlisted_github_repos(tmp_path: Path) -> None:
    other = "https://api.github.com/repos/someone/private-thing/actions/artifacts/1/zip"
    r_other = respx.get(other).mock(return_value=httpx.Response(200, content=_zip({
        "a.combined.bin": IMAGE})))
    await ff.resolve_firmware_local({"url": other}, dest_dir=tmp_path, token="ghs_secret")
    assert "authorization" not in r_other.calls[0].request.headers
    r_ok = respx.get(ZIP_URL).mock(return_value=httpx.Response(200, content=_zip({
        "a.combined.bin": IMAGE})))
    await ff.resolve_firmware_local({"url": ZIP_URL}, dest_dir=tmp_path, token="ghs_secret")
    assert r_ok.calls[0].request.headers["authorization"] == "Bearer ghs_secret"


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://api.github.com/repos/adafruit/Adafruit_Wippersnapper_Arduino/x", True),
        ("https://API.GITHUB.COM/repos/gundry-consultancy/anything/x", True),
        ("https://raw.githubusercontent.com/Gundry-Consultancy/r/main/fw.bin", True),
        ("http://api.github.com/repos/adafruit/Adafruit_Wippersnapper_Arduino/x", False),
        ("https://api.github.com:8443/repos/adafruit/Adafruit_Wippersnapper_Arduino/x", False),
        ("https://u:p@api.github.com/repos/adafruit/Adafruit_Wippersnapper_Arduino/x", False),
        ("https://api.github.com/repos/adafruit/Adafruit_CircuitPython/x", False),
        ("https://api.github.com/user", False),
        ("https://objects.githubusercontent.com/github-production-release-asset/1/2", False),
        ("https://raw.githubusercontent.com.evil.example/adafruit/x/fw.bin", False),
        ("https://github.com/adafruit/Adafruit_Wippersnapper_Arduino/releases/x.bin", False),
        ("https://api.github.com/repos/../../x", False),
    ],
)
def test_token_for_url(url: str, sent: bool) -> None:
    assert (ff.token_for_url(url, "t") == "t") is sent
    assert ff.token_for_url(url, None) is None


def test_artifact_repo_allowlist(monkeypatch) -> None:
    monkeypatch.delenv("HIL_FIRMWARE_FETCH_REPOS", raising=False)
    with pytest.raises(ff.FirmwareFetchError, match="not allowed .*HIL_FIRMWARE_FETCH_REPOS"):
        ff.validate_artifact_spec({**ART, "repo": "someone/private"})
    assert ff.validate_artifact_spec({**ART, "repo": "gundry-consultancy/x"})
    with pytest.raises(ff.FirmwareFetchError, match="owner/name"):
        ff.validate_artifact_spec({**ART, "repo": "../.."})
    monkeypatch.setenv("HIL_FIRMWARE_FETCH_REPOS", "someone/*")
    assert ff.validate_artifact_spec({**ART, "repo": "someone/private"})
    with pytest.raises(ff.FirmwareFetchError, match="not allowed"):
        ff.validate_artifact_spec(ART)


async def test_artifact_and_url_together_are_refused(tmp_path: Path, authed_client) -> None:
    with pytest.raises(ff.FirmwareFetchError, match="not both"):
        await ff.resolve_firmware_local(
            {"artifact": ART, "url": "https://evil.example/fw.bin"}, dest_dir=tmp_path, token="t")
    body = {
        "target": {"device": {"id": "dut"}, "pool": "public"},
        "script": "firmware-bench",
        "params": {"firmware": {"artifact": ART, "url": "https://evil.example/fw.bin"}},
    }
    r = await authed_client.post("/v1/jobs", json=body)
    assert r.status_code == 422 and "not both" in r.text


async def test_chunked_upload_caps(monkeypatch) -> None:
    from hil_controller import mcp_server

    received: list = []
    one = base64.b64encode(b"x" * 1024).decode()
    async with create_connected_server_and_client_session(_server(received)) as session:
        # a wrong first index leaves no entry behind
        bad = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "ghost", "index": 3, "content_base64": one})
        assert bad.isError and "expected index 0" in bad.content[0].text
        for i in range(mcp_server.FIRMWARE_UPLOADS_MAX):
            r = await session.call_tool("upload_firmware_chunk", {
                "upload_id": f"u{i}", "index": 0, "content_base64": one})
            assert not r.isError, r.content
        full = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "one-too-many", "index": 0, "content_base64": one})
        assert full.isError and "already in progress" in full.content[0].text
        # finishing one frees a slot
        done = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "u0", "index": 1, "content_base64": one, "final": True,
            "filename": "a.bin"})
        assert not done.isError, done.content
        monkeypatch.setattr(mcp_server, "FIRMWARE_UPLOADS_TOTAL_MAX", 3 * 1024)
        over = await session.call_tool("upload_firmware_chunk", {
            "upload_id": "u1", "index": 1, "content_base64": one})
        assert over.isError and "Too much unfinished" in over.content[0].text
    assert len(received) == 1


async def test_file_upload_needs_a_firmware_source_suffix(tmp_path: Path) -> None:
    secret = tmp_path / "id_rsa"
    secret.write_bytes(b"not firmware")
    async with create_connected_server_and_client_session(
        _server([], local_files=True)
    ) as session:
        r = await session.call_tool(
            "upload_firmware_file", {"path": str(secret), "filename": "x.bin"})
        assert r.isError and ".bin, .uf2 or .hex" in r.content[0].text
