"""Resolve a firmware image to a controller-local path for firmware-bench.

firmware-bench copies ``params.firmware.path`` (a path ON THE CONTROLLER) to the
bench. CI can supply that file three ways, all resolving to a local path here:

* ``path``  — already on the controller (legacy / pre-staged).
* ``url``   — the controller downloads it (public release assets; optional
              ``sha256`` verification, optional bearer token for private URLs).
* uploaded  — via ``POST /v1/firmware`` (see api/firmware.py), which stores the
              bytes through :func:`store_uploaded_firmware` and returns a path
              the job then passes as ``params.firmware.path``.
* artifact  — ``{"artifact": {"repo", "run_id", "name"}, "member"?}``: a GitHub
              Actions artifact, looked up through the GitHub API and downloaded
              with the controller's token, so CI's exact image is flashed (#28).

Kept dependency-light (httpx, hashlib) and side-effect-narrow so it's testable.
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import re
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

#: Default glob for the firmware member inside a zip when ``firmware.member`` is
#: unset. A combined image flashes cleanly at 0x0; override ``member`` + ``offset``
#: for app-only bins (e.g. ``*qtpy_esp32s3_n4r2*.bin`` flashed at 0x10000).
DEFAULT_ZIP_MEMBER = "*combined.bin"


class FirmwareFetchError(RuntimeError):
    """Firmware could not be resolved to a local file."""


GITHUB_API = "https://api.github.com"
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

#: Repos ``HIL_FIRMWARE_FETCH_TOKEN`` may be used for (artifact lookups and
#: token-bearing downloads) when ``HIL_FIRMWARE_FETCH_REPOS`` is unset: a
#: comma-separated list of ``owner/name`` globs, matched case-insensitively.
DEFAULT_FETCH_REPOS = (
    "Gundry-Consultancy/*",
    "adafruit/Adafruit_Wippersnapper_Arduino",
    "adafruit/Adafruit_Wippersnapper_Python",
)
#: Largest zip / file download and largest extracted firmware member.
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_MEMBER_BYTES = 64 * 1024 * 1024


def allowed_fetch_repos() -> list[str]:
    """``HIL_FIRMWARE_FETCH_REPOS`` (comma-separated globs), else the defaults."""
    raw = os.environ.get("HIL_FIRMWARE_FETCH_REPOS", "")
    pats = [p.strip() for p in raw.split(",") if p.strip()]
    return pats or list(DEFAULT_FETCH_REPOS)


def repo_allowed(repo: str, patterns: list[str] | None = None) -> bool:
    """True when *repo* (``owner/name``) matches an allowed glob (any case)."""
    r = repo.lower()
    pats = allowed_fetch_repos() if patterns is None else patterns
    return any(fnmatch.fnmatchcase(r, p.lower()) for p in pats)


def _valid_repo(repo: str) -> bool:
    if not _REPO_RE.fullmatch(repo):
        return False
    return all(seg.strip(".") for seg in repo.split("/"))  # no ".", "..", "..."


def _repo_from_url(url: str) -> str | None:
    """The ``owner/name`` a GitHub URL belongs to, or None.

    Only ``https://api.github.com/repos/<owner>/<name>/...`` and
    ``https://raw.githubusercontent.com/<owner>/<name>/...`` name a repo; any
    other host, scheme, port or userinfo (and GitHub URLs whose path carries no
    repo, e.g. release-asset blobs) gives None."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port not in (None, 443) or parts.username or parts.password:
        return None
    host = (parts.hostname or "").lower()
    segs = [s for s in parts.path.split("/") if s]
    if host == "api.github.com" and len(segs) >= 3 and segs[0] == "repos":
        repo = f"{segs[1]}/{segs[2]}"
    elif host == "raw.githubusercontent.com" and len(segs) >= 2:
        repo = f"{segs[0]}/{segs[1]}"
    else:
        return None
    return repo if _valid_repo(repo) else None


def token_for_url(url: str, token: str | None) -> str | None:
    """*token* if it may be sent to *url*, else None.

    ``HIL_FIRMWARE_FETCH_TOKEN`` only ever goes to GitHub (``api.github.com`` /
    ``raw.githubusercontent.com`` over https) and only for a repo on
    :func:`allowed_fetch_repos`. A job's ``params.firmware.url`` pointing at any
    other host is fetched without it, so a job submitter can't capture the
    token or read another repo's private artifacts with it."""
    if not token:
        return None
    repo = _repo_from_url(url)
    if repo is None or not repo_allowed(repo):
        return None
    return token


def validate_artifact_spec(spec: Any) -> dict[str, Any]:
    """Check ``params.firmware.artifact``; return it normalised.

    ``{"repo": "owner/name", "run_id": <int>, "name": "<artifact name>"}``.
    Raises :class:`FirmwareFetchError` naming the bad field.
    """
    if not isinstance(spec, dict):
        raise FirmwareFetchError("firmware.artifact must be an object {repo, run_id, name}")
    unknown = set(spec) - {"repo", "run_id", "name"}
    if unknown:
        raise FirmwareFetchError(f"firmware.artifact: unknown key(s) {sorted(unknown)}")
    repo = str(spec.get("repo") or "")
    if not _valid_repo(repo):
        raise FirmwareFetchError("firmware.artifact.repo must be 'owner/name'")
    if not repo_allowed(repo):
        raise FirmwareFetchError(
            f"firmware.artifact.repo {repo!r} is not allowed on this controller "
            "(HIL_FIRMWARE_FETCH_REPOS)"
        )
    run_id = spec.get("run_id")
    if isinstance(run_id, str) and run_id.isdigit():
        run_id = int(run_id)
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise FirmwareFetchError("firmware.artifact.run_id must be a positive integer")
    name = str(spec.get("name") or "").strip()
    if not name:
        raise FirmwareFetchError("firmware.artifact.name is required")
    return {"repo": repo, "run_id": run_id, "name": name}


async def resolve_artifact_url(
    spec: dict[str, Any],
    *,
    token: str | None,
    client: httpx.AsyncClient | None = None,
    api: str = GITHUB_API,
) -> str:
    """The ``archive_download_url`` of a run's artifact (by exact name)."""
    art = validate_artifact_spec(spec)
    if not token:
        raise FirmwareFetchError(
            "firmware.artifact needs a GitHub token on the controller "
            "(HIL_FIRMWARE_FETCH_TOKEN, actions:read on the repo)"
        )
    url = f"{api}/repos/{art['repo']}/actions/runs/{art['run_id']}/artifacts"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    own = client is None
    http = client or httpx.AsyncClient(timeout=30, follow_redirects=True)
    try:
        resp = await http.get(url, headers=headers, params={"name": art["name"], "per_page": 100})
    except httpx.HTTPError as exc:
        raise FirmwareFetchError(f"GitHub artifact lookup failed: {exc}") from exc
    finally:
        if own:
            await http.aclose()
    if resp.status_code != 200:
        raise FirmwareFetchError(
            f"GitHub artifact lookup for {art['repo']} run {art['run_id']} failed: "
            f"HTTP {resp.status_code}"
        )
    found = [a for a in (resp.json().get("artifacts") or []) if a.get("name") == art["name"]]
    if not found:
        raise FirmwareFetchError(
            f"no artifact named {art['name']!r} in {art['repo']} run {art['run_id']}"
        )
    live = [a for a in found if not a.get("expired")]
    if not live:
        raise FirmwareFetchError(f"artifact {art['name']!r} has expired")
    return str(live[0]["archive_download_url"])


def _sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def download_to(
    url: str,
    dest: str | Path,
    *,
    sha256: str | None = None,
    token: str | None = None,
    timeout: float = 120.0,
) -> str:
    """Download ``url`` to ``dest`` (streaming), optionally verifying ``sha256``.

    A ``token`` is sent as ``Authorization: Bearer`` only where
    :func:`token_for_url` allows it (GitHub, allowed repos); httpx drops it on a
    cross-origin redirect. Raises :class:`FirmwareFetchError` on HTTP error,
    a download over :data:`MAX_DOWNLOAD_BYTES`, or a digest mismatch.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    token = token_for_url(url, token)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as http:
            async with http.stream("GET", url, headers=headers) as r:
                r.raise_for_status()
                size = 0
                with open(dest, "wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            raise FirmwareFetchError(
                                f"download from {url} exceeds {MAX_DOWNLOAD_BYTES} bytes"
                            )
                        f.write(chunk)
    except httpx.HTTPError as exc:
        raise FirmwareFetchError(f"download failed for {url}: {exc}") from exc
    if sha256:
        got = _sha256_file(dest)
        if got.lower() != sha256.lower():
            raise FirmwareFetchError(f"sha256 mismatch for {url}: expected {sha256}, got {got}")
    return str(dest)


def _is_zip_source(url: str, fw: dict) -> bool:
    """True if ``fw.url`` should be treated as a zip we extract a member from.

    A ``member`` key forces zip handling; otherwise the URL shape decides
    (``...zip`` or a GitHub Actions artifact ``.../artifacts/<id>/zip``)."""
    if fw.get("member"):
        return True
    u = url.rstrip("/").lower()
    return u.endswith(".zip") or u.endswith("/zip")


async def _extract_zip_member(
    url: str,
    *,
    dest_dir: str | Path,
    member: str,
    token: str | None,
    sha256: str | None,
    log_fn: Callable[[str], None],
) -> str:
    """Download a zip (``url``) and extract the single member matching *member*.

    Everything is logged via *log_fn* (no hidden steps): the URL, the downloaded
    zip's own sha256 (informational — GitHub repackages artifact zips so this is
    NOT stable across downloads), the full member list, the chosen member, and
    its size + sha256. ``sha256`` (when given) verifies the EXTRACTED MEMBER (the
    firmware bytes — stable), not the zip."""
    zip_dest = Path(dest_dir) / f"artifact-{uuid.uuid4().hex}.zip"
    sent = token_for_url(url, token)
    log_fn(f"firmware: downloading zip {url} (token={'yes' if sent else 'no'})")
    await download_to(url, zip_dest, token=token)
    zip_sha = _sha256_file(zip_dest)
    log_fn(
        f"firmware: downloaded zip {zip_dest.name} "
        f"({zip_dest.stat().st_size} bytes) sha256={zip_sha}"
    )
    with zipfile.ZipFile(zip_dest) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        log_fn(f"firmware: zip contains {len(names)} member(s); selecting with glob {member!r}")
        matches = sorted(
            n
            for n in names
            if fnmatch.fnmatch(n, member) or fnmatch.fnmatch(os.path.basename(n), member)
        )
        if not matches:
            raise FirmwareFetchError(
                f"no zip member matching {member!r} in {url}; members={names}"
            )
        if len(matches) > 1:
            log_fn(
                f"firmware: WARNING {len(matches)} members match {member!r}: "
                f"{matches}; using {matches[0]}"
            )
        chosen = matches[0]
        if zf.getinfo(chosen).file_size > MAX_MEMBER_BYTES:
            raise FirmwareFetchError(
                f"zip member {chosen!r} is larger than {MAX_MEMBER_BYTES} bytes"
            )
        data = zf.read(chosen)
    out = Path(dest_dir) / os.path.basename(chosen)
    out.write_bytes(data)
    member_sha = hashlib.sha256(data).hexdigest()
    log_fn(
        f"firmware: extracted member {chosen!r} → {out.name} "
        f"({len(data)} bytes) sha256={member_sha}"
    )
    if sha256:
        if member_sha.lower() != sha256.lower():
            raise FirmwareFetchError(
                f"sha256 mismatch for member {chosen!r}: expected {sha256}, got {member_sha}"
            )
        log_fn(f"firmware: member sha256 verified == expected {sha256}")
    else:
        log_fn("firmware: no expected sha256 supplied — member hash logged but NOT verified")
    try:
        zip_dest.unlink()
    except OSError:
        pass
    return str(out)


async def resolve_firmware_local(
    fw: dict,
    *,
    dest_dir: str | Path,
    token: str | None = None,
    on_line: Callable[[str], None] | None = None,
) -> str:
    """Return a controller-local path for the ``firmware`` param dict.

    ``fw`` is ``params.firmware``. Accepted shapes (logged via *on_line*):

    * ``{"path": ...}`` — already on the controller (returned as-is).
    * ``{"url": ..., "sha256"?: ...}`` — a direct file download (``sha256``
      verifies the downloaded file).
    * ``{"artifact": {"repo", "run_id", "name"}, "member"?, "sha256"?}`` — a
      GitHub Actions artifact: its zip URL is looked up with ``token`` and then
      handled as the zip form below.
    * ``{"url": <zip>, "member"?: <glob>, "sha256"?: ...}`` — a zip (a GitHub
      Actions ``.../artifacts/<id>/zip`` or any ``*.zip``): the zip is downloaded
      (with ``token`` as ``Authorization: Bearer`` for private/artifact URLs),
      the member matching ``member`` (default ``*combined.bin``) is extracted, and
      ``sha256`` (when given) verifies the EXTRACTED member. The flash ``offset``
      lives alongside (``firmware.offset``, default 0x0) and is honoured by the
      flash stage.

    Every download/extract/verify step is logged through *on_line* so nothing is
    hidden. Raises :class:`FirmwareFetchError` if nothing is usable."""
    log_fn = on_line or (lambda _m: None)
    if fw.get("artifact") and fw.get("url"):
        raise FirmwareFetchError("firmware: set artifact or url, not both")
    if fw.get("artifact"):
        art = validate_artifact_spec(fw["artifact"])
        log_fn(
            f"firmware: looking up artifact {art['name']!r} of {art['repo']} run "
            f"{art['run_id']} (token={'yes' if token else 'no'})"
        )
        fw = {**fw, "url": await resolve_artifact_url(art, token=token)}
        log_fn(f"firmware: artifact zip {fw['url']}")
    path = fw.get("path")
    if path:
        if not os.path.isfile(path):
            raise FirmwareFetchError(f"firmware path does not exist on controller: {path}")
        log_fn(f"firmware: using pre-staged path {path}")
        return str(path)
    url = fw.get("url")
    if url:
        if _is_zip_source(url, fw):
            member = fw.get("member") or DEFAULT_ZIP_MEMBER
            if not fw.get("member"):
                log_fn(f"firmware: no member glob set, defaulting to {DEFAULT_ZIP_MEMBER!r}")
            return await _extract_zip_member(
                url,
                dest_dir=dest_dir,
                member=member,
                token=token,
                sha256=fw.get("sha256"),
                log_fn=log_fn,
            )
        name = url.rstrip("/").rsplit("/", 1)[-1] or f"firmware-{uuid.uuid4().hex}.bin"
        dest = Path(dest_dir) / name
        sent = token_for_url(url, token)
        log_fn(f"firmware: downloading {url} → {name} (token={'yes' if sent else 'no'})")
        out = await download_to(url, dest, sha256=fw.get("sha256"), token=token)
        log_fn(
            f"firmware: downloaded {name} ({Path(out).stat().st_size} bytes) "
            f"sha256={_sha256_file(out)}"
            + (" (verified)" if fw.get("sha256") else " (not verified)")
        )
        return out
    raise FirmwareFetchError(
        "firmware-bench: provide params.firmware.path or .url (or upload via POST /v1/firmware)"
    )


def store_uploaded_firmware(
    data: bytes, *, store_dir: str | Path, filename: str | None = None
) -> dict:
    """Persist uploaded firmware bytes; return an asset dict (id/filename/path/size_bytes/sha256).

    Backs ``POST /v1/firmware`` — the returned ``path`` is what a job passes as
    ``params.firmware.path``.
    """
    store = Path(store_dir)
    store.mkdir(parents=True, exist_ok=True)
    fid = uuid.uuid4().hex
    safe = (os.path.basename(filename) if filename else "") or "firmware.bin"
    dest = store / f"{fid}-{safe}"
    dest.write_bytes(data)
    return {
        "id": fid,
        "filename": safe,
        "path": str(dest),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
