"""Launch a per-session protomq broker on the controller — without editing it.

protomq is cloned + built fresh per session (like the arduino-ws setup), then
started with its own ``npm start``. We never modify protomq: the launcher reads
the ``... listening on port N`` lines protomq already prints on boot to learn
the MQTT/API/WS ports it actually bound, so whatever a given protomq build does
about port selection is honoured automatically.

protomq runs on the controller (the LAN address the freshly-flashed DUT reaches
the broker at), so the long-running ``npm start`` is spawned as a local
subprocess the launcher owns and can reliably ``terminate()`` on teardown —
avoiding the orphaned-node-on-port-1884 problem noted in the tachyon runbook.
Clone + build go through the controller transport's ``exec``.

Log forwarding and script activation (the pytest autoresponder/echo setup) reuse
:class:`ProtoMQObserver`; this module only owns the process + port discovery.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import PurePosixPath
from typing import Any, Optional

log = logging.getLogger(__name__)


class ProtomqLaunchError(RuntimeError):
    """Clone / build / start failed, or ports never appeared."""


# protomq boot lines, e.g.
#   "MQTT listening on port 1884"
#   "HTTP frontend & API listening on port 5173"
#   "MQTT-via-WebSocket listening on port 8888"
_PORT_RES: dict[str, re.Pattern[str]] = {
    "mqtt": re.compile(r"\bMQTT listening on port\b[^\d]*(\d+)", re.IGNORECASE),
    "api": re.compile(r"\bAPI listening on port\b[^\d]*(\d+)", re.IGNORECASE),
    "ws": re.compile(r"\bWebSocket listening on port\b[^\d]*(\d+)", re.IGNORECASE),
}


def parse_listen_ports(text: str) -> dict[str, int]:
    """Extract any ``{mqtt,api,ws}`` ports announced in *text*.

    Tolerant of the exact wording ("HTTP frontend & API listening on port",
    "MQTT-via-WebSocket listening on port") — keyed on the distinctive token in
    each line. The MQTT pattern deliberately requires "MQTT listening" so the
    "MQTT-via-WebSocket listening" line is matched only as ``ws``.
    """
    out: dict[str, int] = {}
    for key, rx in _PORT_RES.items():
        m = rx.search(text or "")
        if m:
            out[key] = int(m.group(1))
    return out


def clone_argv(
    repo: str,
    ref: str,
    work_dir: str,
    *,
    pat: str | None = None,
    credential_helper: str | None = None,
) -> list[str]:
    """``git clone --depth 1 --branch <ref> <repo> <work_dir>`` with optional auth.

    Auth precedence mirrors git-source jobs: a per-repo ``pat`` embedded in the
    https URL takes priority; otherwise a ``credential.helper`` (e.g. the bench's
    ``!sudo gh auth git-credential``) is used. Public repos need neither.
    """
    url = repo
    if pat and url.startswith("https://"):
        url = url.replace("https://", f"https://{pat}@", 1)
    argv = ["git"]
    if not pat and credential_helper:
        argv += ["-c", f"credential.helper={credential_helper}"]
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        argv += ["clone", "--depth", "1", "--no-checkout", url, work_dir]
    else:
        argv += ["clone", "--depth", "1", "--branch", ref, url, work_dir]
    return argv


#: protobuf source repo + ref protomq's import-protos pulls the V2 protos from,
#: cloned as the sibling ``../Wippersnapper_Protobuf`` that ``.env.example.json``
#: points at. V1 protos are already bundled in protomq's displays-v2-testing.
PROTOBUF_REPO_DEFAULT = "https://github.com/adafruit/Wippersnapper_Protobuf.git"
PROTOBUF_REF_DEFAULT = "api-v2"
PROTOBUF_DIR_NAME = "Wippersnapper_Protobuf"


#: Build steps run (chained) inside the clone dir. Mirrors the known-good
#: arduino-ws setup: install deps, import protobufs, build the web bundle that
#: protomq's main.js requires before it will start.
BUILD_COMMAND = (
    "cp -f .env.example.json .env.json && npm ci && npm run import-protos && npm run build-web"
)


def start_argv(active_script: str | None = None) -> list[str]:
    """``npm start`` (optionally passing protomq's ``--active-script``)."""
    argv = ["npm", "start"]
    if active_script:
        argv += ["--", f"--active-script={active_script}"]
    return argv


# The JS below runs with ``node`` inside the job's protoMQ checkout, so it encodes
# and decodes with exactly the protos this broker imported (``protobufs.js``:
# the V2 bundle from ``protobuf_ref`` plus protoMQ's committed V1 bundle).
#
# SEND_JSON_JS takes ``{"type": <fully-qualified message>, "payload": {...}}``.
# The payload is validated field by field first (protobufjs ``fromObject``
# otherwise silently drops unknown fields and enum names), with errors naming
# the full field path. snake_case keys are accepted and mapped to the camelCase
# names protobufjs uses. The message is then wrapped in its envelope by schema
# search, never by a hard-coded field number:
#
# - V2 (``ws.*``): the ``ws.signal.BrokerToDevice`` field (or field of a field,
#   e.g. ``ws.display.Write`` -> ``display.write``) whose type is the message.
# - V1 (``wippersnapper.*``): the ``wippersnapper.signal.v1.*Request`` for one
#   broker subtopic (``signals/broker/<sub>``), mirroring protoMQ's
#   ``V1_SIGNAL_SUBTOPICS``, or the checkin ``CreateDescriptionResponse``.
#
# Output: ``{api, type, envelope, path, v1_topic_suffix, hex, normalized}``.
SEND_JSON_JS = r"""
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const pb = await import(pathToFileURL(process.cwd() + '/protobufs.js'));
const rootV2 = pb.default;
const rootV1 = pb.protobufRootV1 || null;
rootV2.resolveAll();
if (rootV1) rootV1.resolveAll();
const req = JSON.parse(process.argv[1] ?? readFileSync(0, 'utf8'));
const V1_PREFIX = 'wippersnapper.signal.v1.';
const V1_CHECKIN = 'wippersnapper.description.v1.CreateDescriptionResponse';
const V1_B2D = {
  '': 'CreateSignalRequest', i2c: 'I2CRequest', ds18x20: 'Ds18x20Request',
  servo: 'ServoRequest', pwm: 'PWMRequest', pixel: 'PixelsRequest',
  uart: 'UARTRequest', display: 'DisplayRequest',
};
const strip = n => n.replace(/^\./, '');
// Same rule as protobufjs util.camelCase (which named the fields): first
// character kept, then _<lowercase letter> -> uppercase; _<digit> stays.
const camel = k => k.charAt(0) + k.slice(1).replace(/_([a-z])/g, (_, c) => c.toUpperCase());
const INT32 = ['int32', 'sint32', 'sfixed32'];
const UINT32 = ['uint32', 'fixed32'];
const INT64 = ['int64', 'uint64', 'sint64', 'fixed64', 'sfixed64'];

// Field lookups use own properties only: type.fields is a plain object, so
// `__proto__`, `constructor`, `toString` ... would otherwise resolve through
// Object.prototype and pass as fields. Output objects have a null prototype
// and values are stored with defineProperty, so no key can reach a prototype
// setter or be inherited by protobufjs' fromObject.
const RESERVED = new Set(['__proto__', 'constructor', 'prototype']);
const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const put = (o, k, v) => Object.defineProperty(
  o, k, { value: v, enumerable: true, writable: true, configurable: true });

function normalize(type, obj, path) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj))
    throw Error(path + ': object required for ' + strip(type.fullName));
  const out = Object.create(null);
  for (const [rawKey, value] of Object.entries(obj)) {
    const label = path + '.' + rawKey;
    if (RESERVED.has(rawKey)) throw Error(label + ': reserved key, not a protobuf field');
    const key = own(type.fields, rawKey) ? rawKey : camel(rawKey);
    const field = own(type.fields, key) ? type.fields[key] : undefined;
    if (!field)
      throw Error(label + ': unknown field of ' + strip(type.fullName) + ' (fields: '
        + type.fieldsArray.map(f => f.name).join(', ') + ')');
    if (own(out, key)) throw Error(label + ': field given twice');
    if (value === null || value === undefined) continue;
    const check = (item, itemLabel) => {
      const resolved = field.resolvedType;
      if (resolved && resolved.values) {
        const valid = typeof item === 'string' ? own(resolved.values, item)
          : Number.isInteger(item) && Object.values(resolved.values).includes(item);
        if (!valid)
          throw Error(itemLabel + ': unknown enum value ' + JSON.stringify(item) + ' for '
            + strip(resolved.fullName) + ' (values: '
            + Object.keys(resolved.values).join(', ') + ')');
        return item;
      }
      if (resolved && resolved.fields) return normalize(resolved, item, itemLabel);
      if (field.type === 'string' && typeof item !== 'string')
        throw Error(itemLabel + ': string required');
      if (field.type === 'bool' && typeof item !== 'boolean')
        throw Error(itemLabel + ': boolean required');
      if (INT32.includes(field.type) || UINT32.includes(field.type)) {
        const unsigned = UINT32.includes(field.type);
        if (!Number.isInteger(item) || item < (unsigned ? 0 : -2147483648)
            || item > (unsigned ? 4294967295 : 2147483647))
          throw Error(itemLabel + ': ' + field.type + ' integer out of range');
      } else if (INT64.includes(field.type)) {
        if (!Number.isInteger(item) && !(typeof item === 'string' && /^-?\d+$/.test(item)))
          throw Error(itemLabel + ': ' + field.type + ' integer required');
      } else if (['float', 'double'].includes(field.type) && !Number.isFinite(item)) {
        throw Error(itemLabel + ': finite number required');
      } else if (field.type === 'bytes' && typeof item !== 'string') {
        throw Error(itemLabel + ': base64 string required');
      }
      return item;
    };
    if (field.map) {
      if (typeof value !== 'object' || Array.isArray(value))
        throw Error(label + ': map object required');
      const m = Object.create(null);
      for (const [k, v] of Object.entries(value)) {
        if (RESERVED.has(k)) throw Error(label + '[' + k + ']: reserved map key');
        put(m, k, check(v, label + '[' + k + ']'));
      }
      put(out, key, m);
    } else if (field.repeated) {
      if (!Array.isArray(value)) throw Error(label + ': array required');
      put(out, key, value.map((v, i) => check(v, label + '[' + i + ']')));
    } else {
      put(out, key, check(value, label));
    }
  }
  for (const oneof of type.oneofsArray) {
    const set = oneof.oneof.filter(k => own(out, k) && out[k] != null);
    if (set.length > 1)
      throw Error(path + ': oneof ' + oneof.name + ' takes one of ' + set.join(', '));
  }
  return out;
}

function lookup(name) {
  const n = strip(String(name || ''));
  const tries = n.startsWith('wippersnapper.') ? [['v1', rootV1]]
    : n.startsWith('ws.') ? [['v2', rootV2]] : [['v2', rootV2], ['v1', rootV1]];
  for (const [api, root] of tries) {
    if (!root) continue;
    try { return { api, type: root.lookupType(n) }; } catch (e) { /* next */ }
  }
  throw Error('unknown message type ' + JSON.stringify(name)
    + ' in the protos this protoMQ imported'
    + (n.startsWith('wippersnapper.') && !rootV1 ? ' (this protoMQ has no V1 bundle)' : ''));
}

function pathsTo(from, target, depth) {
  const direct = from.fieldsArray
    .filter(f => !f.repeated && !f.map && f.resolvedType === target).map(f => [f.name]);
  if (direct.length || depth <= 1) return direct;
  const out = [];
  for (const f of from.fieldsArray) {
    if (f.repeated || f.map || !f.resolvedType || !f.resolvedType.fields) continue;
    for (const p of pathsTo(f.resolvedType, target, depth - 1)) out.push([f.name, ...p]);
  }
  return out;
}

function wrap(path, inner) {
  return path.reduceRight((acc, key) => ({ [key]: acc }), inner);
}

const { api, type } = lookup(req.type);
const typeName = strip(type.fullName);
const payload = normalize(type, req.payload, typeName);
let envelope, path = [], suffix = null;
if (api === 'v2') {
  envelope = pb.BrokerToDevice;
  if (type !== envelope) {
    path = (() => {
      const found = pathsTo(envelope, type, 2);
      if (found.length !== 1)
        throw Error(typeName + (found.length ? ' is ambiguous inside ' : ' is not reachable from ')
          + 'ws.signal.BrokerToDevice (send its parent message instead)'
          + (found.length ? ': ' + found.map(p => p.join('.')).join(', ') : ''));
      return found[0];
    })();
  }
} else if (typeName === V1_CHECKIN) {
  envelope = type; suffix = 'info/status/broker';
} else {
  const hits = [];
  for (const [sub, short] of Object.entries(V1_B2D)) {
    let env;
    try { env = rootV1.lookupType(V1_PREFIX + short); } catch (e) { continue; }
    if (env === type) { hits.push([sub, env, []]); continue; }
    for (const p of pathsTo(env, type, 2)) hits.push([sub, env, p]);
  }
  if (hits.length !== 1)
    throw Error(typeName + (hits.length ? ' is ambiguous across V1 subtopics: '
      + hits.map(h => (h[0] || 'signals/broker') + ':' + h[2].join('.')).join(', ')
      : ' is not sendable broker->device in V1 (no signals/broker subtopic request carries it)'));
  [suffix, envelope, path] = hits[0];
  suffix = 'signals/broker' + (suffix ? '/' + suffix : '');
}
const message = envelope.fromObject(wrap(path, payload));
const error = envelope.verify(message);
if (error) throw Error(strip(envelope.fullName) + ': ' + error);
const bytes = envelope.encode(message).finish();
console.log(JSON.stringify({
  api, type: typeName, envelope: strip(envelope.fullName), path, v1_topic_suffix: suffix,
  hex: Buffer.from(bytes).toString('hex'),
  normalized: envelope.toObject(message, { enums: String, longs: String }),
}));
"""

#: Back-compat name: ``encode_payload`` (``payload_json``) now runs the same
#: script with ``type = ws.signal.BrokerToDevice``.
ENCODE_JSON_JS = SEND_JSON_JS

#: Decode captured MQTT frames (``[{topic, hex}]``) by topic shape with the
#: job's own ``decodeByTopic`` (ws-b2d / ws-d2b -> V2, wprsnpr -> V1).
DECODE_FRAMES_JS = r"""
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const pb = await import(pathToFileURL(process.cwd() + '/protobufs.js'));
const frames = JSON.parse(process.argv[1] ?? readFileSync(0, 'utf8'));
const opts = { enums: String, longs: String, bytes: String };
function fallback(topic, buf) {
  if (topic.includes('/ws-b2d/'))
    return { version: 'v2', name: 'BrokerToDevice', direction: 'b2d', type: pb.BrokerToDevice,
             message: pb.BrokerToDevice.decode(buf) };
  if (topic.includes('/ws-d2b/'))
    return { version: 'v2', name: 'DeviceToBroker', direction: 'd2b', type: pb.DeviceToBroker,
             message: pb.DeviceToBroker.decode(buf) };
  return null;
}
const out = frames.map(({ topic, hex }) => {
  const buf = Buffer.from(hex, 'hex');
  let d = null;
  try { d = pb.decodeByTopic ? pb.decodeByTopic(topic, buf) : fallback(topic, buf); }
  catch (e) { d = null; }
  if (!d) return { topic, hex, decoded: false };
  return { topic, decoded: true, version: d.version, name: d.name, direction: d.direction,
           json: d.type.toObject(d.message, opts) };
});
console.log(JSON.stringify(out));
"""

#: Decoding is per call; cap what one node invocation carries.
MAX_DECODE_FRAMES = 64


def _node_error(stderr: str | None) -> str:
    """The thrown message from node's stderr (``Error: ...``), not the stack."""
    text = (stderr or "").strip()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Error: "):
            return line[len("Error: "):][:1000]
    return text[:1000]


LineSink = Callable[[str], Awaitable[None]] | Callable[[str], None]


class ProtomqLauncher:
    """Clone + build + start one protomq instance; discover its bound ports."""

    def __init__(
        self,
        *,
        controller_transport: Any,
        repo: str,
        ref: str,
        work_dir: PurePosixPath | str,
        active_script: str | None = None,
        on_line: LineSink | None = None,
        pat: str | None = None,
        credential_helper: str | None = None,
        proto_repo: str = PROTOBUF_REPO_DEFAULT,
        proto_ref: str = PROTOBUF_REF_DEFAULT,
    ) -> None:
        self.controller_transport = controller_transport
        self.repo = repo
        self.ref = ref
        self.work_dir = str(work_dir)
        self.active_script = active_script
        self.on_line = on_line
        self.pat = pat
        self.credential_helper = credential_helper
        self.proto_repo = proto_repo
        self.proto_ref = proto_ref

        self.mqtt_port: int | None = None
        self.api_port: int | None = None
        self.ws_port: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._proto_source: dict[str, str] | None = None

    # ------------------------------------------------------------------ #
    # clone + build                                                       #
    # ------------------------------------------------------------------ #

    def _proto_dir(self) -> str:
        """Sibling path ``../Wippersnapper_Protobuf`` relative to the protomq dir."""
        return str(PurePosixPath(self.work_dir).parent / PROTOBUF_DIR_NAME)

    async def _clone(self, repo: str, ref: str, dest: str, what: str) -> None:
        argv = clone_argv(repo, ref, dest, pat=self.pat, credential_helper=self.credential_helper)
        res = await self.controller_transport.exec(argv)
        if getattr(res, "exit_status", 0) != 0:
            raise ProtomqLaunchError(
                f"{what} clone failed (exit {res.exit_status}): {(res.stderr or '').strip()[:300]}"
            )

        if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
            git = argv[: argv.index("clone")]
            for command in (
                [*git, "fetch", "--depth", "1", "origin", ref],
                ["git", "checkout", "--detach", "FETCH_HEAD"],
            ):
                res = await self.controller_transport.exec(command, cwd=dest)
                if getattr(res, "exit_status", 0) != 0:
                    raise ProtomqLaunchError(f"{what} pinned checkout failed")

    async def clone_and_build(self) -> None:
        """Clone protomq + its sibling protobuf source, then build the bundle.

        protomq's import-protos reads ``../Wippersnapper_Protobuf/proto`` (V2);
        V1 protos are already bundled in the protomq branch.
        """
        await self._clone(self.repo, self.ref, self.work_dir, "protomq")
        await self._clone(
            self.proto_repo, self.proto_ref, self._proto_dir(), "Wippersnapper_Protobuf"
        )
        build = await self.controller_transport.exec(
            ["bash", "-c", BUILD_COMMAND], cwd=self.work_dir
        )
        if getattr(build, "exit_status", 0) != 0:
            raise ProtomqLaunchError(
                f"protomq build failed (exit {build.exit_status}): {(build.stderr or '').strip()[:300]}"  # noqa: E501
            )

        for label, directory in (("protomq", self.work_dir), ("protobuf", self._proto_dir())):
            revision = await self.controller_transport.exec(
                ["git", "rev-parse", "HEAD"], cwd=directory
            )
            sha = (revision.stdout or "").strip()
            if revision.exit_status != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                raise ProtomqLaunchError(f"cannot verify {label} source revision")
            await self._forward(f"BUILD_SOURCE component={label} sha={sha}")
        await self._forward("PROTOBUF_IMPORT_VERDICT ok=true command=npm_run_import-protos")

    async def _node(self, script: str, arg: Any, what: str) -> Any:
        # The JSON argument goes over stdin, not argv: up to MAX_DECODE_FRAMES
        # frames (or a large payload) can pass Linux's 128 KiB per-argument
        # limit (MAX_ARG_STRLEN). The scripts still accept it as argv[1].
        result = await self.controller_transport.exec(
            ["node", "--input-type=module", "-e", script],
            cwd=self.work_dir,
            stdin=json.dumps(arg).encode("utf-8"),
        )
        if result.exit_status != 0:
            raise ProtomqLaunchError(f"{what} failed: {_node_error(result.stderr)}")
        return json.loads(result.stdout)

    async def encode_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Encode a ``ws.signal.BrokerToDevice`` JSON object with this job's schema."""
        return await self.encode_message("ws.signal.BrokerToDevice", payload)

    async def encode_message(self, message_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate + encode *payload* as *message_type*, wrapped in its envelope.

        Unknown fields / enum names / wrong value types fail before anything is
        published, with the full field path in the error. See ``SEND_JSON_JS``.
        """
        return dict(
            await self._node(
                SEND_JSON_JS,
                {"type": message_type, "payload": payload},
                "protobuf JSON encoding",
            )
        )

    async def decode_frames(self, frames: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Decode captured ``[{topic, hex}]`` frames with this job's ``decodeByTopic``."""
        if not frames:
            return []
        return list(
            await self._node(DECODE_FRAMES_JS, frames[:MAX_DECODE_FRAMES], "protobuf decoding")
        )

    async def protobuf_source(self) -> dict[str, str]:
        """``{ref, sha, version}`` of the Wippersnapper_Protobuf this broker imported.

        ``version`` is the checkout's ``VERSION`` file (e.g. ``2.0.0-alpha.6``);
        "" when the file is absent. Read lazily, once.
        """
        if self._proto_source is None:
            proto_dir = self._proto_dir()
            sha = await self.controller_transport.exec(["git", "rev-parse", "HEAD"], cwd=proto_dir)
            # git, not `cat`: git is already required here and works on every
            # controller OS (the checkout is a fresh clone, so HEAD == the tree).
            ver = await self.controller_transport.exec(
                ["git", "show", "HEAD:VERSION"], cwd=proto_dir
            )
            self._proto_source = {
                "ref": self.proto_ref,
                "sha": (sha.stdout or "").strip() if sha.exit_status == 0 else "",
                "version": (ver.stdout or "").strip() if ver.exit_status == 0 else "",
            }
        return dict(self._proto_source)

    # ------------------------------------------------------------------ #
    # port discovery from a line stream                                   #
    # ------------------------------------------------------------------ #

    async def _consume_until_ready(
        self, lines: AsyncIterator[str], *, ready_timeout: float
    ) -> None:
        """Read boot lines, recording ports, until MQTT+API are known.

        Each line is also forwarded to ``on_line``. Raises
        :class:`ProtomqLaunchError` if the broker doesn't announce its MQTT and
        API ports within ``ready_timeout`` seconds.
        """

        async def _pump() -> None:
            async for raw in lines:
                line = raw.rstrip("\n")
                await self._forward(line)
                found = parse_listen_ports(line)
                self.mqtt_port = found.get("mqtt", self.mqtt_port)
                self.api_port = found.get("api", self.api_port)
                self.ws_port = found.get("ws", self.ws_port)
                if self.mqtt_port and self.api_port:
                    return

        try:
            await asyncio.wait_for(_pump(), timeout=ready_timeout)
        except TimeoutError as exc:
            raise ProtomqLaunchError(
                f"protomq did not announce MQTT+API ports within {ready_timeout}s "
                f"(mqtt={self.mqtt_port}, api={self.api_port})"
            ) from exc

    async def _forward(self, line: str) -> None:
        if self.on_line is None:
            return
        try:
            res = self.on_line(line)
            if asyncio.iscoroutine(res):
                await res
        except Exception:  # noqa: BLE001 — a log sink must never break the launcher
            log.warning("protomq on_line sink raised", exc_info=True)

    # ------------------------------------------------------------------ #
    # start / stop                                                        #
    # ------------------------------------------------------------------ #

    async def start(self, *, ready_timeout: float = 90.0) -> None:
        """Spawn ``npm start`` locally, block until ports are known, keep draining.

        Assumes protomq runs on the controller (a local subprocess) so teardown
        can kill it deterministically.
        """
        self._proc = await asyncio.create_subprocess_exec(
            *start_argv(self.active_script),
            cwd=self.work_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # New session → own process group, so teardown can signal the whole
            # tree. ``npm start`` forks ``sh -c node main.js`` → ``node main.js``;
            # terminating only npm orphans node on the MQTT port (the bug this
            # avoids — see the tachyon orphaned-node note in the module docstring).
            start_new_session=True,
        )
        assert self._proc.stdout is not None

        async def _line_iter() -> AsyncIterator[str]:
            assert self._proc is not None and self._proc.stdout is not None
            async for b in self._proc.stdout:
                yield b.decode("utf-8", errors="replace")

        gen = _line_iter()
        await self._consume_until_ready(gen, ready_timeout=ready_timeout)
        # Keep draining stdout for the rest of the session so logs keep flowing
        # and the pipe never fills (which would stall node).
        self._drain_task = asyncio.create_task(self._drain(gen), name="protomq-drain")

    async def _drain(self, gen: AsyncIterator[str]) -> None:
        try:
            async for line in gen:
                await self._forward(line.rstrip("\n"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("protomq drain ended: %s", exc)

    def _signal_tree(self, sig: int) -> None:
        """Signal the broker's whole process group, falling back to the proc.

        ``npm start`` spawns ``node main.js`` as a child; signalling only the
        ``npm`` process leaves ``node`` holding the MQTT port. The process was
        started with ``start_new_session=True`` so its PID is the group leader —
        ``killpg`` reaches npm + node + any helpers in one shot. ``getpgid`` /
        ``killpg`` are POSIX-only; on other platforms we degrade to the proc.
        """
        proc = self._proc
        if proc is None or proc.pid is None:
            return
        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        try:
            if getpgid and killpg:
                killpg(getpgid(proc.pid), sig)
            elif sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError):
            pass

    async def stop(self) -> None:
        """Terminate the broker process *group* and stop draining."""
        if self._drain_task is not None:
            self._drain_task.cancel()
            try:
                await self._drain_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._drain_task = None
        if self._proc is not None and self._proc.returncode is None:
            self._signal_tree(signal.SIGTERM)
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except TimeoutError:
                self._signal_tree(signal.SIGKILL)
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=5.0)
                except TimeoutError:
                    log.warning("protomq process did not exit after SIGKILL")
        self._proc = None
