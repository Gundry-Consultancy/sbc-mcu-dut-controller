"""asyncssh-backed HostTransport implementation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path, PurePosixPath
from typing import Any

from hil_controller.hosts.base import ExecResult

log = logging.getLogger(__name__)

#: ``ExecResult.exit_status`` when the remote exit status is unknown: asyncssh
#: reports ``None`` when the command died on a signal or the channel closed
#: before an exit status arrived. It must never read as success (0), and it is
#: not 1 either, so three-state checks such as ``host_recovery._node_state``
#: (``test -e``: 0 present, 1 absent, else unknown) report it as unknown.
UNKNOWN_EXIT_STATUS = -1


def _exit_status(proc: Any) -> tuple[int, str]:
    """``(exit_status, stderr note)`` for an asyncssh result or process.

    A ``None`` exit status maps to :data:`UNKNOWN_EXIT_STATUS` with a note
    naming the signal when asyncssh reports one.
    """
    status = getattr(proc, "exit_status", None)
    if status is not None:
        return int(status), ""
    sig = getattr(proc, "exit_signal", None)
    name = sig[0] if isinstance(sig, tuple) and sig else None
    why = f"killed by signal {name}" if name else "no exit status (channel closed)"
    return UNKNOWN_EXIT_STATUS, f"[ssh] remote exit status unknown: {why}\n"


class SSHTransport:
    def __init__(
        self,
        host: str,
        user: str = "pi",
        key_path: Path | None = None,
        known_hosts: str | None = None,
        connect_timeout: float = 10.0,
    ) -> None:
        self.host = host
        self.user = user
        self.key_path = key_path
        self.known_hosts = known_hosts  # path to known_hosts file, or None to disable checking
        self.connect_timeout = connect_timeout

    def _connect_kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "host": self.host,
            "username": self.user,
            "connect_timeout": self.connect_timeout,
        }
        if self.key_path:
            kw["client_keys"] = [str(self.key_path)]
        if self.known_hosts is None:
            kw["known_hosts"] = None
        else:
            kw["known_hosts"] = self.known_hosts
        return kw

    async def exec(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        stdin: bytes | None = None,
        cwd: str | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> ExecResult:
        import asyncssh

        # Inline env as `KEY=val` assignments before the command. asyncssh's
        # ``env=`` sends SSH SETENV requests that sshd silently drops unless it's
        # configured with a matching ``AcceptEnv`` — so custom vars (e.g.
        # WS_REAL_DISPLAY_TEST, the injected MQTT_HOST/PORT, secrets) never reach
        # the remote process. Prefixing the command sets them reliably.
        env_prefix = ""
        if env:
            env_prefix = "".join(f"{k}={_shell_quote(str(v))} " for k, v in env.items())
        cmd = env_prefix + " ".join(_shell_quote(a) for a in argv)
        if cwd:
            cmd = f"cd {_shell_quote(cwd)} && {cmd}"

        # asyncssh runs channels in str/UTF-8 mode: input must be str (bytes
        # raise "utf_8_encode() argument 1 must be str, not bytes"), and output
        # is decoded strictly unless errors="replace" is set. Our stdin is always
        # text we encoded ourselves, so decoding back is lossless.
        ssh_input = stdin.decode("utf-8") if isinstance(stdin, (bytes, bytearray)) else stdin

        kw = self._connect_kwargs()
        if on_line is None:
            async with asyncssh.connect(**kw) as conn:
                result = await conn.run(
                    cmd, env=env, input=ssh_input, encoding="utf-8", errors="replace"
                )
            status, note = _exit_status(result)
            return ExecResult(
                exit_status=status,
                stdout=result.stdout or "",
                stderr=(result.stderr or "") + note,
            )

        # Streaming path: fire on_line per stdout line as it arrives (HIL capture
        # reacts to in-test WS_HIL_CAPTURE markers) while accumulating the full
        # output and stderr for the run.log asset.
        out_parts: list[str] = []
        err_parts: list[str] = []
        async with asyncssh.connect(**kw) as conn:
            async with conn.create_process(
                cmd, env=env, encoding="utf-8", errors="replace"
            ) as proc:
                if ssh_input is not None:
                    proc.stdin.write(ssh_input)
                    proc.stdin.write_eof()

                async def _pump_out() -> None:
                    async for line in proc.stdout:
                        out_parts.append(line)
                        try:
                            on_line(line.rstrip("\n"))
                        except Exception:  # pragma: no cover - must not kill the run
                            log.exception("on_line callback raised")

                async def _pump_err() -> None:
                    async for line in proc.stderr:
                        err_parts.append(line)

                await asyncio.gather(_pump_out(), _pump_err())
                await proc.wait()
                rc, note = _exit_status(proc)
                if note:
                    err_parts.append(note)

        return ExecResult(exit_status=rc, stdout="".join(out_parts), stderr="".join(err_parts))

    async def stream(self, argv: list[str]) -> AsyncIterator[bytes]:
        import asyncssh

        cmd = " ".join(_shell_quote(a) for a in argv)
        kw = self._connect_kwargs()

        async with asyncssh.connect(**kw) as conn:
            async with conn.create_process(cmd, encoding="utf-8", errors="replace") as proc:
                async for line in proc.stdout:
                    yield line.encode() if isinstance(line, str) else line

    async def copy_to(self, local: Path, remote: PurePosixPath) -> None:
        import asyncssh

        kw = self._connect_kwargs()
        async with asyncssh.connect(**kw) as conn:
            await asyncssh.scp(str(local), (conn, str(remote)))

    async def copy_from(self, remote: PurePosixPath, local: Path) -> None:
        import asyncssh

        kw = self._connect_kwargs()
        async with asyncssh.connect(**kw) as conn:
            await asyncssh.scp((conn, str(remote)), str(local))

    async def healthcheck(self) -> bool:
        try:
            result = await self.exec(["true"])
            return result.exit_status == 0
        except Exception as exc:
            log.debug("SSH healthcheck failed for %s: %s", self.host, exc)
            return False


def _shell_quote(s: str) -> str:
    """Minimal shell quoting — wrap in single quotes, escape embedded singles."""
    return "'" + s.replace("'", "'\"'\"'") + "'"
