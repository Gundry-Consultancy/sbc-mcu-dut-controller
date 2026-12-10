"""Collect ``*_VERDICT key=value ...`` log lines into a job summary (issue #29).

Stages report their outcome as verdict lines in the event stream
(``CHECKIN_VERDICT ok=true uid=...``, ``INJECT_VERDICT ...``,
``PICOTOOL_VERDICT ...``, ``PROTO_SEND_VERDICT ...``). The worker feeds every
log message on a :data:`VERDICT_STREAMS` stream through
:func:`collect_verdicts`; on the terminal state the collected dict is written to ``jobs.summary`` as JSON, so
``GET /v1/jobs/{id}`` answers "did it check in?" without scraping events.
The last line of each verdict wins.
"""

from __future__ import annotations

import re
from typing import Any

#: ``FOO_VERDICT`` anywhere in a line (after a timestamp / stream prefix).
_VERDICT_RE = re.compile(r"\b([A-Z][A-Z0-9_]*_VERDICT)\b(.*)")
#: ``key=value`` / ``key="value with spaces"`` pairs after the verdict name.
_KV_RE = re.compile(r'([A-Za-z_][\w.-]*)=("([^"]*)"|\S*)')
#: Most verdict names / keys kept, and longest value, so a noisy log can't
#: grow the summary without bound.
MAX_VERDICTS = 64
#: Log streams verdicts are read from: the controller's own stage log
#: (``ctx.log_line`` -> ``bench``). DUT serial, broker output and script
#: stdout/stderr are not trusted: firmware printing ``CHECKIN_VERDICT ok=true``
#: on its UART must not set the job's summary.
VERDICT_STREAMS = frozenset({"bench"})
MAX_KEYS = 32
MAX_VALUE = 300


def parse_verdict_line(line: str) -> tuple[str, dict[str, str]] | None:
    """``("CHECKIN_VERDICT", {"ok": "true", ...})`` for a verdict line, else None."""
    m = _VERDICT_RE.search(line or "")
    if not m:
        return None
    fields: dict[str, str] = {}
    for kv in _KV_RE.finditer(m.group(2)):
        if len(fields) >= MAX_KEYS:
            break
        value = kv.group(3) if kv.group(3) is not None else kv.group(2)
        fields[kv.group(1)] = value[:MAX_VALUE]
    return m.group(1), fields


def collect_verdicts(text: Any, into: dict[str, dict[str, str]]) -> None:
    """Add every verdict line in *text* (one message, maybe multi-line) to *into*."""
    if not isinstance(text, str) or "_VERDICT" not in text:
        return
    for line in text.splitlines():
        parsed = parse_verdict_line(line)
        if parsed is None:
            continue
        name, fields = parsed
        if name not in into and len(into) >= MAX_VERDICTS:
            continue
        into[name] = fields
